"""Whose laptops are told about a finished investigation.

The database is replaced by a small stand-in that keeps the routes table in a
dict, so these tests cover what the module decides and not its SQL.
"""

import contextlib
import json
import types

import pytest

from chat.backend.agent.tools import laptop_routing_tool as tool
from services.laptop import finding_routes, findings
from services.laptop.store import Install


def _person(user_id, name, **more):
    return (user_id, name, more.get("email", "%s@example.com" % user_id), "admin",
            more.get("github_login", ""), "", "")


ADA, GRACE, LINUS = _person("ada", "Ada"), _person("grace", "Grace"), _person("linus", "", github_login="torvalds")


class Database:
    """laptop_finding_routes, and the people of one org who have a laptop."""

    def __init__(self):
        self.routes = {}
        self.people = [ADA, GRACE, LINUS]
        self.rowcount = 0
        self._result = []

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.rowcount, self._result = 0, []
        if sql.startswith("SELECT u.id"):
            self._result = list(self.people)
        elif sql.startswith("SELECT org_id FROM laptop_finding_routes"):
            route = self.routes.get(params[0])
            if route and not route["decided"]:
                self._result = [(route["org_id"],)]
        elif sql.startswith("INSERT INTO laptop_finding_routes"):
            incident_id, org_id, choose = params
            if incident_id not in self.routes:
                self.routes[incident_id] = {"org_id": org_id, "user_ids": None, "decided": not choose}
                self.rowcount = 1
        elif sql.startswith("UPDATE laptop_finding_routes SET user_ids = %s"):
            self._settle(params[1], params[0])
        elif sql.startswith("UPDATE laptop_finding_routes SET user_ids = NULL"):
            self._settle(params[0], None)
        else:
            raise AssertionError("unexpected statement: %s" % sql)

    def _settle(self, incident_id, user_ids):
        route = self.routes.get(incident_id)
        if route and not route["decided"]:
            route.update(user_ids=user_ids, decided=True)
            self.rowcount = 1

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result


@pytest.fixture
def db(monkeypatch):
    database = Database()

    @contextlib.contextmanager
    def cursor(user_id, org_id=None):
        yield database

    monkeypatch.setattr(finding_routes, "_cursor", cursor)
    from utils.notifications import text_routing
    monkeypatch.setattr(text_routing, "slack_channels_of", lambda user_id, people: {"ada": ["#checkout"]})
    return database


def test_with_people_to_choose_between_the_finding_waits_for_the_routing_run(db):
    assert finding_routes.open_choice("u1", "org-1", "i1") is True
    assert finding_routes.is_open("u1", "i1") is True
    assert db.routes["i1"] == {"org_id": "org-1", "user_ids": None, "decided": False}


def test_the_finding_goes_to_the_laptops_of_the_people_chosen(db):
    finding_routes.open_choice("u1", "org-1", "i1")
    answer = finding_routes.choose("i1", "u1", ["ada", "linus", "ada"])
    assert answer == {"status": "ok", "told": ["Ada", "linus@example.com"]}
    assert db.routes["i1"]["user_ids"] == ["ada", "linus"] and db.routes["i1"]["decided"]
    assert finding_routes.is_open("u1", "i1") is False
    # The choice is made once.
    assert "error" in finding_routes.choose("i1", "u1", ["grace"])
    assert db.routes["i1"]["user_ids"] == ["ada", "linus"]


def test_an_id_that_is_not_on_the_list_settles_nothing(db):
    finding_routes.open_choice("u1", "org-1", "i1")
    answer = finding_routes.choose("i1", "u1", ["ada", "mallory"])
    assert answer["unknown_ids"] == ["mallory"]
    assert finding_routes.is_open("u1", "i1") is True


def test_choosing_nobody_is_a_choice(db):
    finding_routes.open_choice("u1", "org-1", "i1")
    assert finding_routes.choose("i1", "u1", [])["told"] == []
    assert db.routes["i1"] == {"org_id": "org-1", "user_ids": [], "decided": True}
    finding_routes.finish("u1", "i1")
    assert db.routes["i1"]["user_ids"] == []


def test_a_run_that_never_chose_gives_the_finding_to_everyone(db):
    finding_routes.open_choice("u1", "org-1", "i1")
    finding_routes.finish("u1", "i1")
    assert db.routes["i1"] == {"org_id": "org-1", "user_ids": None, "decided": True}


def test_one_person_is_not_a_choice(db):
    db.people = [GRACE]
    assert finding_routes.open_choice("u1", "org-1", "i1") is False
    assert db.routes["i1"] == {"org_id": "org-1", "user_ids": None, "decided": True}


def test_an_org_with_no_laptop_records_nothing(db):
    db.people = []
    assert finding_routes.open_choice("u1", "org-1", "i1") is False
    assert db.routes == {}


def test_an_incident_announced_again_keeps_the_choice_it_has(db):
    finding_routes.open_choice("u1", "org-1", "i1")
    finding_routes.choose("i1", "u1", ["ada"])
    assert finding_routes.open_choice("u1", "org-1", "i1") is False
    assert db.routes["i1"]["user_ids"] == ["ada"]


def test_a_database_that_is_away_holds_nothing(monkeypatch):
    @contextlib.contextmanager
    def cursor(user_id, org_id=None):
        raise RuntimeError("database is away")
        yield

    monkeypatch.setattr(finding_routes, "_cursor", cursor)
    assert finding_routes.open_choice("u1", "org-1", "i1") is False
    assert finding_routes.is_open("u1", "i1") is False
    finding_routes.finish("u1", "i1")  # does not raise


def test_the_run_sees_the_people_with_a_laptop_and_their_channels(db):
    assert finding_routes.people_for("i1", "u1") is None  # nothing held
    finding_routes.open_choice("u1", "org-1", "i1")
    people = finding_routes.people_for("i1", "u1")
    assert [person["id"] for person in people] == ["ada", "grace", "linus"]
    assert people[0] == {"id": "ada", "name": "Ada", "email": "ada@example.com", "role": "admin",
                         "github_login": "", "slack_channels": ["#checkout"]}
    assert people[2]["github_login"] == "torvalds"


# ---------------------------------------------------------------------------
# What a laptop is given
# ---------------------------------------------------------------------------


def test_a_laptop_asks_for_the_findings_settled_on_its_owner_or_on_everyone(monkeypatch):
    seen = {}

    class Cursor:
        def execute(self, sql, params):
            seen["sql"], seen["params"] = " ".join(sql.split()), params

        def fetchall(self):
            return []

    @contextlib.contextmanager
    def org_cursor(user_id, org_id):
        yield Cursor()

    monkeypatch.setattr(findings, "org_cursor", org_cursor)
    install = Install(id="install-1", org_id="org-1", user_id="ada")
    assert findings.pending(install) == []
    assert seen["params"] == ("org-1", "install-1", "install-1", "ada",
                              finding_routes.HOLD_SECONDS, findings.MAX_PER_FETCH)
    assert "r.decided_at IS NOT NULL AND (r.user_ids IS NULL OR %s = ANY(r.user_ids))" in seen["sql"]
    # With no choice on record the finding is held, and not for ever.
    assert "<= (NOW() AT TIME ZONE 'UTC') - %s * INTERVAL '1 second'" in seen["sql"]


# ---------------------------------------------------------------------------
# The run's two tools
# ---------------------------------------------------------------------------


def _state(source="team_routing", incident_id="i1"):
    return types.SimpleNamespace(trigger_metadata={"source": source, "incident_id": incident_id})


def test_the_tools_belong_to_the_run_the_finding_is_held_for(db):
    assert tool.routing_incident_id(_state(), "u1") is None  # nothing held yet
    finding_routes.open_choice("u1", "org-1", "i1")
    assert tool.routing_incident_id(_state(), "u1") == "i1"
    assert tool.routing_incident_id(_state(source="slack"), "u1") is None
    assert tool.routing_incident_id(_state(incident_id="i2"), "u1") is None
    assert tool.routing_incident_id(_state(incident_id=None), "u1") is None
    assert tool.routing_incident_id(_state(), None) is None
    assert tool.routing_incident_id(None, "u1") is None


def test_outside_that_run_the_tools_do_nothing(db, monkeypatch):
    finding_routes.open_choice("u1", "org-1", "i1")
    monkeypatch.setattr(tool, "_incident_id", lambda user_id: None)
    assert "error" in json.loads(tool.list_laptop_recipients(user_id="u1"))
    assert "error" in json.loads(tool.send_laptop_finding(people=["ada"], user_id="u1"))
    assert "error" in json.loads(tool.send_laptop_finding(people=["ada"]))
    assert finding_routes.is_open("u1", "i1") is True


def test_the_run_lists_the_people_and_settles_on_the_ones_it_names(db, monkeypatch):
    finding_routes.open_choice("u1", "org-1", "i1")
    monkeypatch.setattr(tool, "_incident_id", lambda user_id: "i1")
    assert json.loads(tool.list_laptop_recipients(user_id="u1"))["total"] == 3
    assert "error" in json.loads(tool.send_laptop_finding(people="ada", user_id="u1"))
    assert json.loads(tool.send_laptop_finding(people=["ada"], user_id="u1"))["told"] == ["Ada"]
    assert db.routes["i1"]["user_ids"] == ["ada"]


def test_the_laptop_tool_is_a_write_tool():
    from chat.backend.agent.access.mode_access_controller import ModeAccessController

    assert "send_laptop_finding" in ModeAccessController.WRITE_TOOLS_BLOCKED_IN_ASK_MODE


# ---------------------------------------------------------------------------
# The dispatcher: hold the finding, start the run, release it when no run starts
# ---------------------------------------------------------------------------


INCIDENT = {"incident_id": "i1", "alert_title": "Disk full", "aurora_summary": "Disk was full."}


@pytest.fixture
def completed(db, monkeypatch):
    """notify_investigation_completed with every other channel off and the routing run recorded."""
    from unittest.mock import MagicMock

    import services.laptop as laptop
    from utils.notifications import dispatcher, team_routing

    run = MagicMock(return_value=True)
    monkeypatch.setattr(team_routing, "trigger_team_routing_agent", run)
    monkeypatch.setattr(laptop, "runner_enabled", lambda: True)
    monkeypatch.setattr(dispatcher, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, user_id: dict(INCIDENT))
    monkeypatch.setattr(dispatcher, "get_user_preference", lambda user_id, key, default=None: default)
    monkeypatch.setattr(dispatcher, "get_org_preference",
                        lambda org_id, key, default=None, strict=False: False)
    for channel in ("slack", "teams", "google_chat"):
        monkeypatch.setattr(dispatcher, "_has_%s_connected" % channel, lambda user_id: False)
    return run


def test_the_routing_run_is_started_to_choose_whose_laptop_is_told(completed, db):
    from utils.notifications import dispatcher

    dispatcher.notify_investigation_completed("u1", "i1")
    completed.assert_called_once_with("u1", INCIDENT, text_people=False, laptop_people=True)
    assert finding_routes.is_open("u1", "i1") is True


@pytest.mark.parametrize("outcome", [False, RuntimeError("no worker")])
def test_a_routing_run_that_does_not_start_tells_every_laptop(completed, db, outcome):
    from utils.notifications import dispatcher

    completed.side_effect = [outcome]
    dispatcher.notify_investigation_completed("u1", "i1")
    assert db.routes["i1"] == {"org_id": "org-1", "user_ids": None, "decided": True}


def test_one_person_with_a_laptop_starts_no_run(completed, db):
    from utils.notifications import dispatcher

    db.people = [GRACE]
    dispatcher.notify_investigation_completed("u1", "i1")
    completed.assert_not_called()
    assert db.routes["i1"]["decided"] is True and db.routes["i1"]["user_ids"] is None


def test_nothing_is_held_with_the_runner_off_or_for_a_refresh_or_an_unfinished_report(completed, db, monkeypatch):
    import services.laptop as laptop
    from utils.notifications import dispatcher

    dispatcher.notify_investigation_completed("u1", "i1", refresh_only=True)
    monkeypatch.setattr(dispatcher, "_get_incident_data",
                        lambda incident_id, user_id: dict(INCIDENT, unfinished_reason="time_limit"))
    dispatcher.notify_investigation_completed("u1", "i1")
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, user_id: dict(INCIDENT))
    monkeypatch.setattr(laptop, "runner_enabled", lambda: False)
    dispatcher.notify_investigation_completed("u1", "i1")
    assert db.routes == {}
    completed.assert_not_called()
