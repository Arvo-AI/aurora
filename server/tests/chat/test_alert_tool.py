"""manage_alert: who may do what, and what a change asks first."""
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from chat.backend.agent.tools import alert_tool as tool
from services.actions.monitor_verdict import MUTED_UNTIL

MONITOR = "7b0f7a52-3a2e-4c5e-9d0f-0d8f5a7c1b11"


def _in(**when):
    return (datetime.now(timezone.utc) + timedelta(**when)).isoformat()


@pytest.fixture
def rig(monkeypatch):
    from services.actions import monitor_checks
    from utils.auth import command_gate, connector_access, enforcer

    r = SimpleNamespace(code="USER_DECLINED", role=True, guest=None, yes=True, asked=[], sql=[], audit=[],
                        state=SimpleNamespace(trigger_metadata={}, is_background=False, mode="agent"),
                        monitor={"id": MONITOR, "name": "checkout", "instructions": "People can pay.", "enabled": True,
                                 "trigger_config": {"monitor": True, "interval_seconds": 86400}})
    cur = MagicMock(rowcount=1)
    cur.execute.side_effect = lambda sql, params=(): r.sql.append((sql, params))
    cur.fetchone.return_value = (MONITOR,)

    @contextmanager
    def cursor(user_id):
        yield cur, "org-1"

    monkeypatch.setattr(tool, "_cursor", cursor)
    monkeypatch.setattr(monitor_checks, "load_action", lambda cur, org, action_id: r.monitor)
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *a: r.role)
    monkeypatch.setattr(connector_access, "pinned_roles", lambda: r.guest)
    monkeypatch.setattr(connector_access, "may_use", lambda user, connector: True)
    monkeypatch.setattr(command_gate, "gate_action", lambda **k: r.asked.append(k["summary"]) or SimpleNamespace(
        allowed=r.yes, block_reason="not allowed by user", code=r.code))
    monkeypatch.setitem(sys.modules, "chat.backend.agent.tools.cloud_tools", SimpleNamespace(get_state_context=lambda: r.state))
    monkeypatch.setitem(sys.modules, "routes.audit_routes", SimpleNamespace(record_audit_event=lambda *a: r.audit.append(a)))
    r.call = lambda op, **k: json.loads(tool.manage_alert(op, user_id="u1", **k))
    return r


# --- who -----------------------------------------------------------------------------------------

def test_a_viewer_a_guest_and_teams_are_refused(rig):
    rig.role = False
    assert "editor role" in rig.call("mute", alert_id=MONITOR, until=_in(days=1))["error"]
    rig.role, rig.guest = True, frozenset({"viewer"})
    assert "editor role" in rig.call("create", asset="a", watch="b")["error"]
    rig.guest, rig.state.trigger_metadata = None, {"source": "teams"}
    assert "editor role" in rig.call("create", asset="a", watch="b")["error"]


@pytest.mark.parametrize("meta, background, asked", [
    ({}, False, True), ({"source": "slack"}, True, True), ({"source": "chat_messages_route"}, True, True),
    ({}, True, False), ({"source": "prediscovery", "trigger": "manual"}, True, False),
    ({"source": "action", "action_id": "a"}, True, False),
])
def test_only_a_run_a_person_asked_for_makes_an_alert(rig, meta, background, asked):
    rig.state.trigger_metadata, rig.state.is_background = meta, background
    assert ("Only a person" in rig.call("create", asset="a", watch="b").get("error", "")) is not asked


# --- a change waits for a yes ----------------------------------------------------------------------

def test_a_no_changes_nothing(rig):
    rig.yes = False
    assert "Not done" in rig.call("delete", alert_id=MONITOR)["error"]
    assert not any(sql.startswith(("DELETE", "UPDATE")) for sql, _ in rig.sql) and rig.audit == []


@pytest.mark.parametrize("muted", [False, True])
def test_a_changed_alert_is_looked_at_again_at_once_unless_it_is_muted(rig, muted):
    if muted:
        rig.monitor["trigger_config"][MUTED_UNTIL] = _in(days=1)
    done = rig.call("change", alert_id=MONITOR, watch="People can pay by card.")
    sentence, config = rig.sql[-1][1][:2]
    assert sentence == "People can pay by card." and (json.loads(config) == {}) is muted
    assert ("stays muted" in done["then"]) is muted


@pytest.mark.parametrize("quick_checks", [True, False])
def test_the_schedule_it_names_is_the_one_this_install_runs(monkeypatch, quick_checks):
    from services.actions import monitor_checks

    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", str(quick_checks).lower())
    assert (tool.INTERVAL_SECONDS, monitor_checks.HEARTBEAT_SECONDS) == (86400, 900)
    for act in ("create", "change"):
        assert "full look once a day" in tool._then(act) and ("every 15 minutes" in tool._then(act)) is quick_checks


def test_a_mute_ends_on_the_persons_own_clock(rig, monkeypatch):
    end = datetime(2027, 1, 7, 4, 50, tzinfo=timezone.utc)
    for zone, said in (("America/Toronto", "Wed Jan 06, 23:50 EST"), ("nowhere", "Thu Jan 07, 04:50 UTC"), (None, "Thu Jan 07, 04:50 UTC")):
        monkeypatch.setattr(tool, "_cursor", lambda user, zone=zone: _one_row((zone,)))
        assert tool._where_they_are(end, "u1") == said


@pytest.mark.parametrize("status, logged", [("created", ["alert_create"]), ("exists", [])])
def test_only_an_alert_that_was_made_is_in_the_audit_log(rig, monkeypatch, status, logged):
    monkeypatch.setattr(tool, "_create", lambda *_: {"status": status, "alert_id": MONITOR})
    assert rig.call("create", asset="checkout", watch="People can pay.")["status"] == status
    assert [entry[2] for entry in rig.audit] == logged


@contextmanager
def _one_row(row):
    yield MagicMock(fetchone=lambda: row), "org-1"


def test_from_slack_an_alert_is_made_and_never_changed(rig):
    rig.state.trigger_metadata, rig.state.is_background, rig.state.mode = {"source": "slack"}, True, "ask"
    rig.yes, rig.code, rig.monitor = False, "BACKGROUND_DENIED", None
    made = rig.call("create", asset="storefront", watch="People can open the shop.")
    assert made["status"] == "exists" or "full look once a day" in made["then"]
    rig.monitor = {"id": MONITOR, "name": "checkout", "instructions": "x", "enabled": True, "trigger_config": {"monitor": True}}
    for op, more in (("delete", {}), ("change", {"watch": "y"}), ("mute", {"until": _in(days=1)})):
        assert "web chat or by text" in rig.call(op, alert_id=MONITOR, **more)["error"]
    assert not any(sql.startswith(("DELETE", "UPDATE")) for sql, _ in rig.sql)


@pytest.mark.parametrize("until", ["", "soon", _in(days=8), _in(hours=-1)])
def test_a_mute_without_an_end_within_7_days_is_refused_before_asking(rig, until):
    assert "at most 7 days" in rig.call("mute", alert_id=MONITOR, until=until)["error"]
    assert rig.asked == []


def test_a_mute_says_what_and_until_when(rig):
    end = _in(days=2)
    assert rig.call("mute", alert_id=MONITOR, until=end)["status"] == "done"
    assert rig.asked[0].startswith("Mute the Aurora alert 'checkout' until ")
    assert json.loads(rig.sql[-1][1][0]) == {MUTED_UNTIL: end}


@pytest.mark.parametrize("op, more", [("mute", {"until": _in(days=1)}), ("change", {"watch": "y"}), ("delete", {}), ("unmute", {})])
def test_ask_mode_makes_alerts_and_changes_none(rig, op, more):
    rig.state.mode = "ask"
    for source, one in (("aurora", MONITOR), ("datadog", "7")):
        assert "Agent mode" in rig.call(op, source=source, alert_id=one, **more)["error"]
    assert rig.asked == [] and not any(sql.startswith(("DELETE", "UPDATE")) for sql, _ in rig.sql)


# --- against Postgres --------------------------------------------------------------------------------

def _org(cur):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, org, org))
    cur.execute("INSERT INTO users (id, email, password_hash, name, org_id, role) VALUES (%s, %s, 'x', 't', %s, 'admin')",
                (user, user + "@example.com", org))
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    return org, user


def test_one_alert_per_service(db_session):
    cur = db_session.cursor()
    org, user = _org(cur)
    first = tool._create(cur, org, user, "checkout", "People can pay.")
    again = tool._create(cur, org, user, " Checkout ", "People can pay.")
    assert first["status"] == "created" and (again["status"], again["alert_id"], again["on"]) == ("exists", first["alert_id"], True)
    assert tool._create(cur, org, user, "search", "Search works.")["status"] == "created"


# --- beside the other ways in: by text ----------------------------------

def test_by_text_every_change_waits_and_a_delete_takes_the_alerts_name(rig, monkeypatch):
    from utils.auth import waiting_yes

    monkeypatch.setattr(tool, "_monitor_on", lambda *a: None)
    rig.call("create", asset="search", watch="Search works.")
    assert rig.asked == []  # in the web app and Slack making one asks nobody
    rig.state.mode, rig.yes = "confirm", False
    monkeypatch.setattr(waiting_yes, "_state", lambda: rig.state)
    rig.call("create", asset="search", watch="Search works.")
    rig.monitor["name"] = "Bob's shop"
    rig.call("delete", alert_id=MONITOR)
    assert rig.asked[0] == "Make an alert on 'search': Search works."
    assert not any(sql.startswith("DELETE") for sql, _ in rig.sql) and sum("INSERT" in sql for sql, _ in rig.sql) == 1
    assert waiting_yes._plain(waiting_yes._type_back(rig.asked[1])) == waiting_yes._plain("Bob's shop")


def test_a_chat_a_token_asked_to_read_only_makes_no_alert(rig, monkeypatch):
    from utils.auth import command_gate

    monkeypatch.setattr(command_gate, "_told_by_token", lambda mode: mode == "ask")
    assert "read only" in rig.call("create", asset="search", watch="Search works.")["error"]
    assert "alerts" in rig.call("list")


# --- the run that makes monitors after discovery, and asking for it ------------------------------------

@pytest.fixture
def discovery(rig, monkeypatch):
    """The run after discovery, with automatic monitors switched on."""
    from services.actions import auto_monitors

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    rig.state = SimpleNamespace(trigger_metadata={"source": auto_monitors.SOURCE, "trigger": "scheduled"},
                                is_background=True, mode="ask", session_id="run-1")
    rig.recorded, rig.refusal = [], None
    monkeypatch.setattr(tool, "_monitor_on", lambda cur, org, asset: None)
    monkeypatch.setattr(auto_monitors, "refusal", lambda cur, org, session, asset, account: rig.refusal)
    monkeypatch.setattr(auto_monitors, "record", lambda cur, *row: rig.recorded.append(row))
    monkeypatch.setattr(auto_monitors, "known", lambda cur, org: (
        {MONITOR: {"account": "aws 111", "why": "Nothing watched it.", "system": ""}}, [{"asset": "old-shop", "account": ""}]))
    return rig


def test_the_run_after_discovery_makes_a_monitor_and_keeps_why(discovery):
    made = discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")
    assert made["status"] == "created"
    assert discovery.recorded == [("org-1", "run-1", "checkout", "aws 111", "Nothing watched it.", MONITOR)]
    assert discovery.asked == []


def test_the_run_after_discovery_must_say_where_and_why_and_skips_what_it_may_not_make(discovery):
    assert "needs account" in discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111")["error"]
    assert "needs account" in discovery.call("create", asset="checkout", watch="People can pay.", why="Nothing watched it.")["error"]
    discovery.refusal = "This run has made its 10 monitors."
    skipped = discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")
    assert skipped == {"status": "skipped", "why": "This run has made its 10 monitors."}
    assert discovery.recorded == []


@pytest.mark.parametrize("op, more", [
    ("change", {"alert_id": MONITOR, "watch": "x"}), ("mute", {"alert_id": MONITOR, "until": "2999-01-01T00:00:00Z"}),
    ("unmute", {"alert_id": MONITOR}), ("delete", {"alert_id": MONITOR}), ("scan", {}),
    ("mute", {"source": "datadog", "alert_id": "7", "until": "2999-01-01T00:00:00Z"}),
])
def test_the_run_after_discovery_changes_mutes_and_deletes_nothing(discovery, op, more):
    assert "Discovery only makes alerts" in discovery.call(op, **more)["error"]
    assert not [sql for sql, _ in discovery.sql if sql.startswith(("UPDATE", "DELETE"))]


def test_with_the_switch_off_or_without_the_role_the_run_makes_nothing(discovery, monkeypatch):
    discovery.role = False
    assert "editor role" in discovery.call("create", asset="a", watch="b", why="c")["error"]
    discovery.role = True
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    assert "Discovery only makes alerts" in discovery.call("create", asset="a", watch="b", why="c")["error"]
    assert discovery.recorded == []


def test_the_run_after_discovery_is_told_what_it_made_and_what_people_deleted(discovery, monkeypatch):
    monkeypatch.setattr(tool, "fetch_dicts", lambda cur: [
        {"id": MONITOR, "name": "checkout", "instructions": "People can pay.", "enabled": True, "trigger_config": {}},
        {"id": "other", "name": "billing", "instructions": "Invoices go out.", "enabled": True, "trigger_config": {}}])
    listed = discovery.call("list")
    assert listed["deleted"] == [{"asset": "old-shop", "account": ""}]
    assert [(a["asset"], a.get("by_discovery"), a.get("account")) for a in listed["alerts"]] == [
        ("checkout", True, "aws 111"), ("billing", None, None)]
    plain = [{"alert_id": a["alert_id"], "asset": a["asset"], "watch": a["watch"], "on": True, "muted_until": None}
             for a in listed["alerts"]]
    # A person's chat hears which ones Aurora set up and why, and not what the run alone needs.
    discovery.state.trigger_metadata = {"source": "slack"}
    from services.actions import auto_monitors

    monkeypatch.setattr(auto_monitors, "last_run", lambda cur, org: {"state": "running"})
    theirs = discovery.call("list")
    assert "deleted" not in theirs
    assert theirs["last_run_by_aurora"] == {"state": "running"}
    assert theirs["alerts"][0]["why"] == "Nothing watched it."
    # Where it runs is for the run alone.
    assert "account" not in theirs["alerts"][0]
    # A guest, and anyone in Teams, hears what list always said and no more: they act under someone else's id.
    discovery.guest = frozenset({"viewer"})
    assert discovery.call("list") == {"alerts": plain}
    discovery.guest, discovery.state.trigger_metadata = None, {"source": "teams"}
    assert discovery.call("list") == {"alerts": plain}
    # So does someone who may not open the Monitoring page.
    discovery.state.trigger_metadata, discovery.role = {"source": "slack"}, False
    assert discovery.call("list") == {"alerts": plain}


@pytest.mark.parametrize("started, status", [("started", "started"), ("running", "already running"), ("no_owner", "not started"),
                                             ("too_many", "not started")])
def test_asked_to_watch_everything_aurora_starts_the_run_in_ask_mode_too(rig, monkeypatch, started, status):
    from services.actions import auto_monitors

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    calls = []
    monkeypatch.setattr(auto_monitors, "start", lambda user, asked, reply: calls.append((user, asked, reply)) or started)
    rig.state.mode, rig.state.session_id = "ask", "chat-1"
    rig.state.trigger_metadata = {"source": "text", "phone": "+15550100", "chat_id": "c"}
    done = rig.call("scan")
    assert done["status"] == status
    # The result goes back where they asked.
    assert calls == [("u1", True, {"user_id": "u1", "org_id": "org-1", "session_id": "chat-1", "source": "text",
                                   "phone": "+15550100"})]
    assert [entry[2] for entry in rig.audit] == (["alert_scan"] if started == "started" else [])
    if started != "started" and status == "not started":
        # Each reason is told apart: one is for an admin to fix, the other passes by itself.
        assert ("no admin" in done["why"]) is (started == "no_owner")
        assert ("five minutes" in done["why"]) is (started == "too_many")
    if started == "started":
        assert "added to this conversation when it is done." in done["then"]
        assert "Slack" not in done["then"]
        # Where no answer can be sent back later, none is promised.
        rig.state.trigger_metadata = {"source": "google_chat"}
        assert "this conversation" not in rig.call("scan")["then"]
    if started == "running":
        assert "queued or going" in done["then"]
    assert "never ask them what to watch" in tool.description()
    assert "when they named none, call op='scan' and make none yourself (which alerts" in tool.description()
    assert "ask which" not in tool.description()


def test_with_the_switch_off_aurora_still_asks_which_service(rig, monkeypatch):
    from services.actions import auto_monitors

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    monkeypatch.setattr(auto_monitors, "start", lambda *a: pytest.fail("started with the switch off"))
    assert "is off on this install" in rig.call("scan")["error"]
    assert tool.description() == tool.DESCRIPTION
    assert "ask which" in tool.DESCRIPTION


def test_a_viewer_and_a_run_nobody_asked_for_start_no_scan(rig, monkeypatch):
    from services.actions import auto_monitors

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.setattr(auto_monitors, "start", lambda *a: pytest.fail("started"))
    rig.role = False
    assert "editor role" in rig.call("scan")["error"]
    rig.role, rig.state.is_background, rig.state.trigger_metadata = True, True, {"source": "action", "action_id": "a"}
    assert "Only a person" in rig.call("scan")["error"]


def test_by_text_the_scan_waits_for_a_yes(rig, monkeypatch):
    from services.actions import auto_monitors
    from utils.auth import waiting_yes

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.setattr(waiting_yes, "on", lambda: True)
    monkeypatch.setattr(auto_monitors, "start", lambda *a: pytest.fail("started without a yes"))
    rig.yes = False
    assert "Not done" in rig.call("scan")["error"]
    assert rig.asked == ["Find the systems nothing watches and set up a monitor for each, 10 at most"]


def test_only_the_run_after_discovery_reports_services(discovery, monkeypatch):
    from services.actions import auto_monitors

    got = []
    monkeypatch.setattr(auto_monitors, "report", lambda cur, org, session, idle, gone, unreadable, seen, read, counts:
                        got.append((org, session, idle, gone, unreadable, seen, read, counts)) or {"status": "saved"})
    report = lambda **k: json.loads(tool.report_services(user_id="u1", **k))
    assert report(idle=[{"service": "old"}], gone=["shop"], seen=["billing"], read=["aws 111"], found=5, covered=2) == {"status": "saved"}
    assert got == [("org-1", "run-1", [{"service": "old"}], ["shop"], [], ("billing",), ("aws 111",), {"found": 5, "covered": 2})]
    discovery.state.trigger_metadata = {"source": "slack"}
    assert "Only the run" in report(gone=["shop"])["error"]
    assert len(got) == 1


def test_the_run_sees_parts_under_their_system_and_a_person_sees_what_each_is_a_part_of():
    alerts = lambda: [{"alert_id": "p", "asset": "checkout: cache"}, {"alert_id": "s", "asset": "checkout"},  # noqa: E731
                      {"alert_id": "h", "asset": "billing"}]
    its = {"s": {"account": "aws 111", "why": "Takes payments.", "system": ""},
           "p": {"account": "aws 111", "why": "", "system": "s"}}
    assert tool._for_its_run(alerts(), its) == [
        {"alert_id": "s", "asset": "checkout", "by_discovery": True, "why": "Takes payments.", "account": "aws 111",
         "parts": ["checkout: cache"]}, {"alert_id": "h", "asset": "billing"}]
    theirs = alerts()
    tool._say_who_made(theirs, its)
    assert [a.get("part_of") for a in theirs] == ["checkout", None, None]
    assert theirs[2] == {"alert_id": "h", "asset": "billing"}


def test_a_run_that_lost_its_organization_to_another_makes_and_reports_nothing(discovery, monkeypatch):
    from services.actions import auto_monitors

    asked, reported = [], []
    monkeypatch.setattr(auto_monitors, "taken_over", lambda org, hold: asked.append((org, hold)) or True)
    monkeypatch.setattr(auto_monitors, "report", lambda *a, **k: reported.append(a) or {"status": "saved"})
    discovery.state.trigger_metadata["hold"] = "mine"
    made = discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")
    assert made["status"] == "stopped"
    assert json.loads(tool.report_services(user_id="u1", gone=["shop"]))["status"] == "stopped"
    assert (discovery.recorded, reported) == ([], [])
    assert asked == [("org-1", "mine")] * 2
    # While it has the organization, both go through.
    monkeypatch.setattr(auto_monitors, "taken_over", lambda org, hold: False)
    assert discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")["status"] == "created"
    assert json.loads(tool.report_services(user_id="u1", gone=["shop"])) == {"status": "saved"}


def test_a_run_whose_asker_left_meanwhile_makes_and_reports_nothing(discovery, monkeypatch):
    from services.actions import auto_monitors

    seen, reported = [], []
    monkeypatch.setattr(auto_monitors, "taken_over", lambda org, hold: False)
    monkeypatch.setattr(auto_monitors, "asker_lost", lambda org, asker, asked: seen.append((org, asker, asked)) or True)
    monkeypatch.setattr(auto_monitors, "report", lambda *a, **k: reported.append(a) or {"status": "saved"})
    discovery.state.trigger_metadata.update(asked_by="asker", trigger="asked")
    made = discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")
    assert (made["status"], "left the organization" in made["why"]) == ("stopped", True)
    assert json.loads(tool.report_services(user_id="u1", gone=["shop"]))["status"] == "stopped"
    assert (discovery.recorded, reported) == ([], [])
    assert seen == [("org-1", "asker", True)] * 2
    # A run after someone's discovery is for them too, and they need not be able to change monitors.
    discovery.state.trigger_metadata["trigger"] = "discovery"
    discovery.call("create", asset="checkout", watch="People can pay.", account="aws 111", why="Nothing watched it.")
    assert seen[-1] == ("org-1", "asker", False)


def test_a_started_scan_tells_the_chat_which_run_it_is(rig, monkeypatch):
    from services.actions import auto_monitors

    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.setattr(auto_monitors, "start", lambda user, asked, reply: reply.update(run="a" * 32) or "started")
    rig.state.mode, rig.state.session_id = "ask", "chat-1"
    assert rig.call("scan")["run"] == "a" * 32
