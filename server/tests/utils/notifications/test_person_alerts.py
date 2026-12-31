"""When something serious breaks, the most likely person hears at once, once more if they are silent, then the cause."""

import json
import types
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from chat.backend.agent.tools import memory_tool
from services.detection import attention
from services.memory import queries
from utils.notifications import dispatcher, person_alerts as alerts, team_routing

DOWN = "Checkout is down for everyone."
REPORT = {"aurora_summary": "Disk was full."}


def _person(user_id, name, phones=(), role="editor"):
    return {"user_id": user_id, "name": name, "email": "%s@example.com" % user_id, "role": role, "timezone": None,
            "github_login": "gh-" + user_id, "slack_user_id": "", "slack_team_id": "", "phones": list(phones)}


class World:
    """The incidents table, people's Alerts notes and Redis, in memory, on a clock the test moves."""

    def __init__(self):
        self.now, self.on, self.slack, self.answer = 1_800_000_000.0, True, True, ""
        self.people = [_person("ada", "Ada", ["+1"]), _person("grace", "Grace", ["+2"], "admin"), _person("linus", "Linus")]
        self.records, self.due, self.status, self.investigation, self.notes = {}, {}, {}, {}, {}
        self.claims, self.sent, self.dead, self.rows = {}, [], set(), []
        self.monitors, self.acknowledged, self.who, self.kept = {}, set(), "", {}

    @contextmanager
    def get_admin_connection(self):
        yield self

    cursor = get_admin_connection

    def commit(self):
        """Every statement is already in."""

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def execute(self, sql, params):
        records = {key: json.loads(record) for key, record in self.records.items()}
        if sql.startswith("SELECT person_alert FROM incidents WHERE id"):
            self.rows = [(records[params[0]],)] if params[0] in records else []
        elif sql.startswith("SELECT status FROM incidents"):
            self.rows = [(self.status.get(params[0], "investigating"),)]
        elif "'found' IS NOT NULL" in sql:
            self.rows = [(r,) for r in reversed(records.values())
                         if r["kind"] == params[1] and r["found"] and r["at"] > self.now - 3600]
        elif "person_alert_due <= NOW()" in sql:
            self.rows = [(key, self.status.get(key, "investigating"), r, self.investigation.get(key), key in self.acknowledged)
                         for key, r in records.items() if (self.due[key] or self.now + 1) <= self.now]
        elif sql.startswith("UPDATE incidents SET person_alert = %s"):
            self.records[params[2]], self.due[params[2]] = params[0], params[1]
        elif "'number'" in sql or "person_alert->>'what'" in sql:
            self.rows = [(key, r["what"], r["people"][params[0]]) for key, r in records.items()
                         if max(r["people"].get(params[0], {}).get(at, 0) for at in ("last", "said")) > params[4]]
        elif "jsonb_set" in sql:
            for key, r in records.items():
                if r["people"].get(params[0], {}).get("tries"):
                    r["people"][params[0]]["answered"] = True
                    self.records[key] = json.dumps(r)
        elif "FROM actions" in sql:
            self.rows = [(key, config) for key, config in self.monitors.items() if key in params[1]]
        elif "FROM user_memories" in sql:
            self.rows = [(person_id, *note) for person_id, note in self.notes.items()]
        else:  # this person's alerts of a kind since they changed their note, newest first
            assert "ORDER BY created_at DESC LIMIT" in sql
            self.rows = [(r["people"][params[0]],) for r in reversed(records.values()) if r["kind"] == params[2]
                         and r["people"].get(params[0], {}).get("tries") and params[0] not in self.notes]

    def open(self, key="i1", level="DOWN", what=DOWN, named="ada", sure=True, why="", **more):
        """A new incident, and the opening run naming someone (None: it ends without)."""
        self.data = {"incident_id": key, "alert_title": what, "service": "db", "source_type": "datadog",
                     "alert_metadata": {}, "status": "investigating", "aurora_status": "running", **more}
        alerts.opened("u1", key, level, what)
        if named and self.routing.called:
            alerts.name_person("u1", [key], named, sure, why)
        self.routing.reset_mock()
        alerts.finish("u1", {"incident_id": key})

    def later(self, minutes):
        self.now += minutes * 60
        alerts.send_due("u1")

    def told(self):
        said, self.sent = self.sent, []
        return said


@pytest.fixture
def world(monkeypatch):
    w = World()
    w.routing = MagicMock(return_value=True)

    def send(user_id, person, said, incident_id=None, in_slack=""):
        if person["user_id"] in w.dead:
            return ""
        w.sent.append((person["user_id"], said))
        return "text" if person["phones"] else "slack"

    def claim(key, seconds):
        fresh = w.claims.get(key, 0) <= w.now
        w.claims[key] = w.now + seconds if fresh else w.claims[key]
        return fresh

    def recall(key):
        value, until = w.kept.get(key, (None, 0))
        return value if until > w.now else None

    def append(category, title, line, *a, **k):
        w.who += line + "\n"

    def edit(category, title, old, new, **k):
        assert w.who.count(old) == 1
        w.who = w.who.replace(old, new)

    monkeypatch.setattr(memory_tool, "append_to_memory", append)
    monkeypatch.setattr(memory_tool, "edit_memory", edit)
    monkeypatch.setattr(queries, "get_memory_content", lambda *a, **k: w.who)

    def note(cur, org, person_id, *args, content="", **kw):
        w.notes[person_id] = (content or args[-1], None)

    monkeypatch.setattr(alerts, "db_pool", w)
    monkeypatch.setattr(alerts, "time", types.SimpleNamespace(time=lambda: w.now))
    monkeypatch.setattr(alerts, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(alerts, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(alerts, "is_on", lambda org_id: w.on)
    monkeypatch.setattr(alerts, "_ask", lambda user_id, question: w.answer)
    monkeypatch.setattr(alerts, "_people", lambda user_id, org_id, ids=(): {p["user_id"]: p for p in w.people})
    monkeypatch.setattr(alerts, "_send", send)
    monkeypatch.setattr(alerts.store, "org_people", lambda org_id, everyone=False: w.people)
    monkeypatch.setattr(alerts.store, "claim_once", claim)
    monkeypatch.setattr(alerts.store, "recall", recall)
    monkeypatch.setattr(alerts.store, "remember", lambda key, value, seconds: w.kept.update({key: (value, w.now + seconds)}))
    monkeypatch.setattr(alerts.personal, "get_entry", lambda *a, **k: None)
    monkeypatch.setattr(alerts.personal, "create_entry", note)
    monkeypatch.setattr(attention, "daytime_in", lambda zone: True)
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda key, user_id: w.data)
    monkeypatch.setattr(dispatcher, "_has_slack_connected", lambda user_id: w.slack)
    monkeypatch.setattr(team_routing, "trigger_team_routing_agent", w.routing)
    return w


def test_the_person_hears_at_once_then_once_more_then_the_cause(world):
    world.open()
    assert world.told() == [("ada", DOWN + " Reply so I know you saw this. I'm finding the cause now.")]
    world.later(15)
    assert [(who, said.startswith("Second text: ")) for who, said in world.told()] == [("ada", True)]
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert world.told() == [("ada", DOWN + " The cause: Disk was full.")]
    world.later(600)
    assert world.told() == []


@pytest.mark.parametrize("level, slack, expected", [
    ("SERIOUS", True, ["ada"]), ("NORMAL", True, []), ("UNSURE", True, []),
    ("NORMAL", False, ["ada"]),  # nowhere else to hear it
])
def test_only_what_is_serious_is_sent_unless_there_is_no_slack(world, level, slack, expected):
    world.slack = slack
    world.open(level=level)
    assert [who for who, _said in world.told()] == expected


@pytest.mark.parametrize("answer, expected", [("SERIOUS", ["ada"]), ("NORMAL", []), ("", ["ada"])])
def test_an_unsure_one_is_judged_again_when_the_cause_is_known(world, answer, expected):
    world.open(level="UNSURE")
    world.answer = answer
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert [who for who, _said in world.told()] == expected


def test_the_admins_stand_in_when_the_search_names_nobody_or_never_ends(world):
    world.open(named=None)
    assert [who for who, _said in world.told()] == ["grace"]
    world.now += 3600
    world.data = {**world.data, "incident_id": "i2"}
    alerts.opened("u1", "i2", "DOWN", DOWN)
    world.later(6)
    # The second text of the first, and this one: production is down, so it does not wait for that.
    assert [said.startswith("Second text") for _who, said in world.told()] == [True, False]


def test_a_person_no_message_reaches_is_replaced_and_the_old_text_goes_out_when_nobody_is_reached(world):
    world.dead = {"ada"}
    world.open()
    assert [who for who, _said in world.told()] == ["grace"] and alerts.has_alert("u1", "i1")
    world.dead, world.status["i1"] = {"ada", "grace"}, "resolved"
    world.now += 3600
    world.open("i2")
    assert world.told() == [] and not alerts.has_alert("u1", "i2")
    world.dead = set()
    world.later(6)
    world.later(10)
    assert [who for who, _said in world.told()] == ["grace"]


@pytest.mark.parametrize("status, investigation, answered", [
    ("resolved", None, False), ("investigating", None, True)])
def test_no_reminder_after_an_answer_or_once_it_is_resolved(world, status, investigation, answered):
    world.open()
    world.told()
    world.status["i1"] = status
    if answered:
        alerts.answered("org-1", "ada")
    world.later(15)
    assert world.told() == []


def test_a_guess_says_why_and_is_passed_on(world):
    world.open(sure=False, why="you made the last 3 changes to <checkout> https://evil.example/x")
    assert world.told() == [("ada", DOWN + " I think this is yours: you made the last 3 changes to checkout. If not, "
                                           "reply with whose it is. I'm finding the cause now.")]
    texter = types.SimpleNamespace(user_id="ada", trigger_metadata={"source": "text"})
    assert alerts.incidents_of(texter) == [("i1", DOWN)]
    assert alerts.name_person("u1", ["i1"], "@Linus", True, "", texter="ada")["person"] == "Linus"
    assert [who for who, _said in world.told()] == ["linus"]
    assert "already said" in alerts.name_person("u1", ["i1"], "ada", True, "")["error"]
    world.later(20)
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert [who for who, _said in world.told()] == ["linus"]  # no reminder without a number


def test_without_slack_a_serious_one_that_a_note_turns_down_goes_to_the_admins(world):
    world.slack, world.answer, world.notes["ada"] = False, "SLACK", ("Do not text me about disks.", None)
    world.open(level="SERIOUS")
    assert [who for who, _said in world.told()] == ["grace"]


def test_a_name_that_fits_nobody_or_two_people_tells_nobody(world):
    world.open(named=None)
    world.told()
    world.people.append(_person("ada2", "Ada Two"))
    for name in ("ada", "zoe", ""):
        if name != "ada":
            assert "error" in alerts.name_person("u1", ["i1"], name, True, "")
    assert "More than one" in alerts.name_person("u1", ["i1"], "Ada", True, "")["error"]
    assert world.told() == []


def test_a_storm_is_one_message_and_then_one_for_the_rest(world):
    for n in range(7):
        world.open("i%d" % n, level="SERIOUS", what="Thing %d fails." % n)
    assert len(world.told()) == 1
    for n in range(7):
        alerts.concluded("u1", {"incident_id": "i%d" % n, **REPORT})
    world.told()
    world.later(15)
    world.later(1)
    said = [said for _who, said in world.told()]
    assert len(said) == 2 and said[0].startswith("7 alerts. 1) Thing 1 fails. 2)") and "And 3 more." in said[0]
    assert said[1].startswith("6 investigations are done. 1) Thing 1 fails. The cause: Disk was full.")


def test_three_ignored_of_a_kind_stay_on_slack_but_down_still_comes(world):
    for n in range(3):
        world.open("i%d" % n, level="SERIOUS")
        alerts.concluded("u1", {"incident_id": "i%d" % n, **REPORT})
        world.later(15)
        world.now += 4 * 3600
    world.told()
    world.open("i4", level="SERIOUS")
    assert "keep them on Slack" in world.told()[0][1] and "Learned" in world.notes["ada"][0]
    world.now += 3600
    world.open("i5", level="DOWN")
    assert [who for who, _said in world.told()] == ["ada"]


def test_an_investigation_that_failed_first_or_never_ended_says_so(world):
    world.open(aurora_status="error")
    assert "couldn't finish" in world.told()[0][1]
    world.now += 3600
    world.open("i2")
    world.told()
    world.investigation["i2"] = "running"
    world.later(121)
    assert not any("couldn't finish" in said for _who, said in world.told())
    world.investigation["i2"] = "idle"
    world.later(10)
    assert any("couldn't finish" in said for _who, said in world.told())


def test_switched_off_nothing_runs_and_what_was_due_is_dropped(world):
    world.open()
    world.told()
    world.on = None  # Could not be read: nothing is lost.
    world.later(15)
    world.on = False
    assert not alerts.has_alert("u1", "i1")
    alerts.send_due("u1")
    world.on = True
    world.later(60)
    assert world.told() == []
    world.on = False
    world.open("i2")
    assert "i2" not in world.records


@pytest.mark.parametrize("text, expected", [
    ("It broke.\nALERT: DOWN | The shop is down.", ("It broke.", "DOWN", "The shop is down.")),
    ("It broke.\n**ALERT: SERIOUS** | Orders fail.", ("It broke.", "SERIOUS", "Orders fail.")),
    ("It broke.\nALERT: PANIC | x", ("It broke.\nALERT: PANIC | x", "UNSURE", "")),
    ("It broke.\n```\nalert: down | All is down.\n```\nDone.", ("It broke.\n```\n\n```\nDone.", "DOWN", "All is down.")),
    ("ALERT: DOWN | The shop is down.\nIt broke.", ("It broke.", "DOWN", "The shop is down.")),
    ("It broke.", ("It broke.", "UNSURE", "")),
])
def test_the_level_is_read_off_the_opening_summary(text, expected):
    assert alerts.split_level(text) == expected


@pytest.mark.parametrize("muted_by, exists, second_text", [
    (None, True, True), ("person", True, False), ("aurora", True, True), (None, False, False)])
def test_no_second_text_about_a_monitor_a_person_has_muted_or_deleted(world, muted_by, exists, second_text):
    from datetime import datetime, timedelta, timezone

    monitor = "7b0f7a52-3a2e-4c5e-9d0f-0d8f5a7c1b11"
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    if exists:
        world.monitors[monitor] = {"monitor": True, **({"muted_until": until, "muted_by": muted_by} if muted_by else {})}
    world.open(monitor={"action_id": monitor, "name": "db"})
    assert [person for person, _said in world.told()] == ["ada"]
    world.later(16)
    assert bool(world.told()) is second_text


ADA = types.SimpleNamespace(user_id="ada", trigger_metadata={"source": "text"})


def test_down_does_not_wait_for_a_message_about_something_less(world):
    world.open(level="SERIOUS")
    alerts.answered("org-1", "ada")
    world.told()
    world.now += 60
    world.open("i2")
    assert [who for who, _said in world.told()] == ["ada"]
    world.now += 60
    world.open("i3")
    assert world.told() == []  # several that are down still go together


@pytest.mark.parametrize("gone", ["stopped texts", "removed"])
def test_whoever_can_no_longer_be_reached_is_replaced(world, gone):
    world.open()
    world.told()
    if gone == "removed":
        world.people = [p for p in world.people if p["user_id"] != "ada"]
    else:
        world.dead = {"ada"}
    world.later(15)
    assert [who for who, _said in world.told()] == ["grace"]


def test_an_answer_is_enough_even_if_no_message_reaches_them_later(world):
    world.open()
    world.told()
    alerts.answered("org-1", "ada")
    world.dead = {"ada"}
    world.later(15)
    assert world.told() == []


def test_not_mine_is_about_the_last_message_a_cause_too(world):
    world.open(level="SERIOUS", what="Checkout fails.")
    alerts.answered("org-1", "ada")
    world.now += 1000
    world.open("i2", level="SERIOUS", what="Search fails.")
    assert [what for _id, what in alerts.incidents_of(ADA)] == ["Search fails."]
    world.now += 60
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert [what for _id, what in alerts.incidents_of(ADA)] == ["Checkout fails."]


@pytest.mark.parametrize("named, expected", [("Linus", ["linus"]), (None, ["grace"])])
def test_not_mine_without_a_name_goes_to_the_admins_unless_one_follows(world, named, expected):
    world.open()
    world.told()
    alerts.answered("org-1", "ada")
    assert "Ask whose" in alerts.name_person("ada", ["i1"], "", False, "", texter="ada")["told"]
    assert world.told() == []
    if named:
        assert alerts.incidents_of(ADA)
        alerts.name_person("ada", ["i1"], named, True, "", texter="ada")
    world.later(6)
    assert [who for who, _said in world.told()] == expected
    world.later(60)
    assert "ada" not in [who for who, _said in world.told()]


def test_an_answer_nobody_may_read_goes_to_the_admins(world):
    world.open()
    world.told()
    alerts.answered("org-1", "ada")
    alerts.refused("ada")
    alerts.refused("ada")
    assert [who for who, _said in world.told()] == ["grace"]


def test_a_note_is_judged_with_the_time_where_they_are(world, monkeypatch):
    asked = []
    monkeypatch.setattr(alerts, "_ask", lambda user_id, question: asked.append(question) or "TEXT")
    world.people[0]["timezone"] = "America/Toronto"
    world.notes["ada"] = ("No payments texts until January 1.", None)
    world.open(level="SERIOUS")
    assert "(EST)" in asked[0] or "(EDT)" in asked[0]


def test_a_guess_told_only_once_the_cause_is_known_still_says_why(world):
    world.open(level="UNSURE", sure=False, why="you own the db")
    world.answer = "SERIOUS"
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert "I think this is yours: you own the db." in world.told()[0][1]


def test_switched_off_and_on_again_the_text_at_the_end_goes_out(world):
    world.open()
    world.told()
    world.on = False
    world.later(15)
    world.on = True
    assert world.told() == [] and not alerts.has_alert("u1", "i1")


@pytest.mark.parametrize("name", ["Ada", "Pete"])  # said the same before, and nobody at all
def test_a_name_that_leads_nowhere_ends_with_the_admins(world, name):
    world.open()
    alerts.name_person("ada", ["i1"], "Linus", True, "", texter="ada")
    world.told()
    assert "the admins are told" in alerts.name_person("linus", ["i1"], name, True, "", texter="linus")["error"]
    world.later(6)
    assert [who for who, _said in world.told()] == ["grace"]


def test_nobody_else_is_told_when_the_owner_has_it(world):
    world.notes["linus"], world.answer = ("Text me every DOWN.", None), "TEXT"
    world.open()
    assert sorted(who for who, _said in world.told()) == ["ada", "linus"]
    alerts.answered("org-1", "ada")
    alerts.refused("linus")
    alerts.name_person("linus", ["i1"], "", True, "", texter="linus")
    world.later(6)
    assert world.told() == []


def test_theirs_after_all(world):
    world.open()
    alerts.name_person("ada", ["i1"], "", True, "", texter="ada")
    world.told()
    assert alerts.name_person("ada", ["i1"], "ada", True, "", texter="ada")["person"] == "Ada"
    world.later(6)
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert [who for who, _said in world.told()] == ["ada"]


def test_the_admins_hear_all_that_is_left_in_one_message(world):
    for n in range(3):
        world.data = {**getattr(world, "data", {}), "incident_id": "i%d" % n, "alert_title": "Thing %d" % n, "service": "db", "source_type": "datadog",
                      "alert_metadata": {}, "status": "investigating", "aurora_status": "running"}
        alerts.opened("u1", "i%d" % n, "DOWN", "Thing %d is down." % n)
    world.later(6)
    said = [said for _who, said in world.told()]
    assert len(said) == 1 and said[0].startswith("3 alerts. 1) Thing 0")


def test_the_only_admin_says_not_mine_and_the_usual_text_goes_out(world):
    world.people = [p for p in world.people if p["user_id"] == "grace"]
    world.open(named="grace")
    alerts.name_person("grace", ["i1"], "", True, "", texter="grace")
    world.later(6)
    assert not alerts.has_alert("u1", "i1")


def test_a_cause_and_an_alert_do_not_share_a_moment(world):
    world.open(level="SERIOUS", what="Checkout fails.")
    world.now += 1000
    alerts.answered("org-1", "ada")
    world.told()
    world.open("i2", level="SERIOUS", what="Search fails.")
    world.now += 14 * 60
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    world.told()
    world.later(2)
    assert ["Search" in said for _who, said in world.told()] == [True]
    assert alerts.incidents_of(ADA) == [("i2", "Search fails.")]


def test_down_gets_its_second_text_after_fifteen_minutes(world):
    world.open(level="SERIOUS")
    world.now += 60
    world.open("i2")
    world.told()
    world.later(14.5)
    world.told()
    world.later(1)
    assert ["Second text" in said for _who, said in world.told()] == [True]


def test_switched_off_when_it_ends_nothing_more_is_said_once_on_again(world):
    world.open()
    world.told()
    world.on = False
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    world.on = True
    for _ in range(12):
        world.later(15)
    assert world.told() == []


def test_a_second_text_that_holds_the_cause_is_not_followed_by_it(world):
    world.open()
    world.told()
    world.claims["person-alert:org-1:ada:cause_due"] = world.now + 14 * 60  # held back by the cause of another
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    world.later(15)
    said = [said for _who, said in world.told()]
    assert len(said) == 1 and said[0].startswith("Second text") and "The cause: Disk was full." in said[0]
    world.later(1)
    assert world.told() == []


def test_what_is_over_is_said_to_be(world):
    world.open()
    world.told()
    world.status["i1"] = "resolved"
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert world.told() == [("ada", DOWN + " It is over now. The cause: Disk was full.")]


@pytest.mark.parametrize("named, second", [(None, []), ("ada", ["ada"])])
def test_once_an_admin_has_it_the_other_admins_get_no_second_text(world, named, second):
    world.people.append(_person("maya", "Maya", ["+4"], "admin"))
    world.open(named=named)
    assert len(world.told()) == (1 if named else 2)
    alerts.answered("org-1", "maya")
    world.later(15)
    assert [who for who, _said in world.told()] == second


def test_without_slack_an_admin_who_wants_no_texts_lets_the_usual_text_go_out(world):
    world.slack, world.answer, world.notes["grace"] = False, "SLACK", ("No texts at night.", None)
    world.open(named=None)
    assert world.told() == [] and not alerts.has_alert("u1", "i1")


def test_an_account_removed_before_its_first_message_is_replaced(world):
    world.open(level="UNSURE")
    world.people = [p for p in world.people if p["user_id"] != "ada"]
    world.answer = "SERIOUS"
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert [who for who, _said in world.told()] == ["grace"]


def test_theirs_after_all_says_the_cause_they_missed(world):
    world.open()
    alerts.name_person("ada", ["i1"], "Linus", True, "", texter="ada")
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert "Disk was full" in alerts.name_person("ada", ["i1"], "ada", True, "", texter="ada")["alerts"][0]


def test_a_search_still_going_when_the_cause_is_known_is_waited_for(world):
    world.answer = "SERIOUS"
    world.data = {"incident_id": "i1", "alert_title": "High CPU", "service": "db", "source_type": "datadog",
                  "alert_metadata": {}, "status": "investigating", "aurora_status": "running"}
    alerts.opened("u1", "i1", "UNSURE", DOWN)
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert world.told() == []
    alerts.name_person("u1", ["i1"], "ada", True, "")
    assert [who for who, _said in world.told()] == ["ada"]


def test_the_other_admins_get_their_second_text_when_the_one_who_answered_turns_it_down(world):
    world.people.append(_person("maya", "Maya", ["+4"], "admin"))
    world.open(named=None)
    world.told()
    alerts.answered("org-1", "maya")
    world.later(15)
    assert world.told() == []
    alerts.name_person("maya", ["i1"], "", True, "", texter="maya")
    world.later(1)
    assert [who for who, _said in world.told()] == ["grace"]


def test_nobody_is_said_to_be_told_when_no_message_reached_them(world):
    world.open()
    world.dead = {"linus"}
    came = alerts.name_person("ada", ["i1"], "linus", True, "you built it", texter="ada")
    assert came["status"] == "not_reached" and "Linus got NOTHING" in came["result"] and "Grace was messaged instead" in came["result"]
    assert [who for who, _said in world.told()] == ["ada", "grace"]


def test_when_nobody_is_left_the_one_who_answered_is_told_so(world):
    world.people = [p for p in world.people if p["user_id"] != "ada"]
    world.open(named="grace")
    world.dead = {"linus"}
    came = alerts.name_person("grace", ["i1"], "linus", True, "you built it", texter="grace")
    assert "nobody has this alert" in came["result"] and "Grace" not in came["result"]
    assert "Nobody else is left to tell" in alerts.name_person("grace", ["i1"], "", True, "", texter="grace")["told"]


def test_a_message_that_waits_is_not_said_to_have_gone(world):
    world.slack, world.answer, world.notes["linus"] = True, "SLACK", ("Only production down.", None)
    world.open(level="SERIOUS")
    came = alerts.name_person("ada", ["i1"], "linus", True, "", texter="ada")
    assert came["status"] == "not_messaged" and "Only production down" not in json.dumps(came)


def test_whoever_is_named_reads_who_named_them_and_why(world):
    world.open()
    world.told()
    came = alerts.name_person("ada", ["i1"], "grace", True, "you built it", texter="ada")
    assert came["result"] == "Grace was messaged by text." and came["they_read"] == "Ada says this is yours: you built it"
    assert "Ada says this is yours: you built it. If not, reply with whose it is." in world.told()[0][1]


@pytest.mark.parametrize("why, said", [
    ("Is mailer yours?", ""),
    ("Is mailer v2.1 yours?", ""),
    ("you built it.", "you built it"),
    ("you wrote the first version of the mailer and most of the changes since the spring release, so you're the one who knows its "
     "queue best of anyone here", "you wrote the first version of the mailer and most of the changes since the spring release"),
    ("x" * 300, ""),
])
def test_a_reason_is_whole_or_left_out(why, said):
    assert alerts._reason(why) == said


def test_handing_one_service_over_leaves_every_other_line_alone(world):
    kept = "Search, invoices: ask Priya first\n- invoices: Priya (p@example.com), Ada said so, 2026-12-01, %s\n" % alerts._DIRECT
    world.who = kept
    for service, named in (("search", "linus"), ("search", "grace"), ("mailer", "linus")):
        world.data = {}
        world.open(service, service=service)
        alerts.name_person("ada", [service], named, True, "", texter="ada")
    assert world.who.startswith(kept)
    lines = world.who[len(kept):].splitlines()
    assert [line.split(",")[0] for line in lines] == ["- search: Grace (grace@example.com)", "- mailer: Linus (linus@example.com)"]


def test_not_theirs_comes_off_the_line_and_on_it_goes_on(world):
    world.open()
    alerts.name_person("ada", ["i1"], "", False, "", texter="ada")
    assert world.who.startswith("- db: not Ada (ada@example.com), they said so")
    alerts.name_person("ada", ["i1"], "me", False, "", texter="ada")
    assert world.who.startswith("- db: Ada (ada@example.com), they said so") and world.who.count("\n") == 1
    world.who = "db is Priya's\n"
    alerts.name_person("ada", ["i1"], "me", False, "", texter="ada")
    assert world.who == "db is Priya's\n"


def test_an_acknowledgement_in_pagerduty_stops_the_second_text(world):
    world.open()
    world.told()
    world.acknowledged = {"i1"}
    world.later(15)
    assert world.told() == []


def test_an_admin_whose_note_leaves_it_to_slack_does_not_count_as_having_it(world):
    world.people.append(_person("maya", "Maya", ["+4"], "admin"))
    world.answer, world.notes["grace"] = "SLACK", ("Slack only.", None)
    world.open(level="SERIOUS", named=None)
    assert [who for who, _said in world.told()] == ["maya"]
    assert "the admins are told" in alerts.name_person("maya", ["i1"], "", False, "", texter="maya")["told"]
    assert alerts.has_alert("u1", "i1") is False or world.due["i1"]


def _two(world):
    """Two alerts at once: Linus turned down the first."""
    for key, service in (("i1", "shop"), ("i2", "queue")):
        world.open(key, service=service, what="%s is down." % service)
    alerts.name_person("u1", ["i1"], "linus", True, "")
    with alerts._alert("u1", "i1") as (_cur, alert):
        alert["not_theirs"], alert["chosen"] = ["linus"], ["ada"]
    world.told()


def test_one_of_two_that_cannot_be_passed_on_is_said_and_not_lost(world):
    _two(world)
    came = alerts.name_person("ada", ["i1", "i2"], "linus", True, "you built both", texter="ada")
    assert came["alerts"] == ["queue is down."] and came["not_passed_on"].startswith("shop is down.: Linus already said")
    assert "the admins are told" in came["not_passed_on"]
    world.later(6)
    assert "grace" in [who for who, _said in world.told()]


def test_several_handed_over_at_once_say_by_whom(world):
    for key in ("i1", "i2"):
        world.open(key, service=key, what="%s is down." % key)
    world.told()
    came = alerts.name_person("ada", ["i1", "i2"], "grace", True, "you built both", texter="ada")
    [(who, said)] = world.told()
    assert who == "grace" and "Ada says these are yours. If not, reply with whose it is." in said
    assert came["they_read"] == "Ada says these are yours"


def test_a_service_that_only_starts_the_same_or_holds_a_colon_keeps_its_own_line(world):
    world.who = "- db-replica: Priya (p@x), found by Aurora, 2026-12-01, %s\n" % alerts._DIRECT
    world.open(service="db")
    assert world.who.count("\n") == 2
    world.open("i2", service="payments: queue")
    world.open("i3", service="payments")
    assert [line.split(":")[0] for line in world.who.splitlines()] == ["- db-replica", "- db", "- payments queue", "- payments"]


def test_whoever_takes_back_what_they_gave_away_is_kept(world):
    world.open()
    alerts.name_person("ada", ["i1"], "linus", True, "", texter="ada")
    alerts.name_person("ada", ["i1"], "me", False, "", texter="ada")
    assert world.who.startswith("- db: Ada") and world.who.count("\n") == 1
    alert = json.loads(world.records["i1"])
    assert (alert["why"], alert["by"]) == (None, "")


def test_not_theirs_and_over_or_not_urgent_promises_no_admin(world):
    world.open()
    world.open("i2", service="shop", what="The shop is slow.")
    world.status["i1"] = "resolved"
    told = alerts.name_person("ada", ["i1", "i2"], "", True, "", texter="ada")["told"]
    assert "About '%s': It is over, so nobody else is told." % DOWN in told
    assert "About 'The shop is slow.': If no name comes in 5 minutes, the admins are told." in told
    with alerts._alert("u1", "i2") as (_cur, alert):
        alert["level"] = "NORMAL"
    assert "stays in Slack" in alerts.name_person("ada", ["i2"], "", True, "", texter="ada")["told"]


@pytest.mark.parametrize("line", ["- **db**: Priya", "- `db`: Priya", "- [db] Priya", "- db/cache: Priya", "- db -> Priya",
                                  "- db owner is Priya", "db is Priya's", "- db - Priya"])
def test_what_aurora_finds_does_not_compete_with_a_line_a_person_wrote(world, line):
    world.who = line + "\n"
    world.open()
    assert world.who == line + "\n"


@pytest.mark.parametrize("who, stays", [
    ("Linus (l@x), Ada said so", True), ("not Ada (ada@x), they said so", True), ("Linus (l@x), Mary Ada said so", True),
    ("not Linus (l@x), they said so", False)])
def test_what_aurora_finds_does_not_undo_what_a_person_said(world, who, stays):
    email = next(p["email"] for p in world.people if p["name"] == "Ada")
    world.who = "- db: %s, 2026-12-01, %s\n" % (who.replace("ada@x", email), alerts._DIRECT)
    before = world.who
    world.open(why="made the last 3 changes")
    assert (world.who == before) is stays


def test_an_answer_is_kept_beside_a_persons_own_line(world):
    world.who = "- db: ask the platform team\n"
    world.open()
    alerts.name_person("ada", ["i1"], "linus", True, "", texter="ada")
    assert world.who.startswith("- db: ask the platform team\n- db: Linus")


@pytest.mark.parametrize("report, said", [
    ("The payments deploy lowered the pool to 5", "The cause: The payments deploy lowered the pool to 5."),
    ("Root cause not determined.", "I couldn't find the cause for certain."),
    ("The root cause could not be determined because Aurora cannot see the cluster.",
     "I couldn't find the cause for certain because Aurora cannot see the cluster."),
    ("Unable to determine the root cause: no logs were kept.", "I couldn't find the cause for certain: no logs were kept."),
    ("No root cause was found.", "I couldn't find the cause for certain."),
    ("The cause was not a bad deploy but a full disk.", "The cause was not a bad deploy but a full disk."),
    ("The most likely root cause is under-provisioned storage", "The most likely root cause is under-provisioned storage."),
    ("Root cause: a full disk", "The cause: a full disk."),
    ("p95 > 4.5 s since the deploy", "The cause: p95 over 4.5 s since the deploy."),
])
def test_a_report_without_a_cause_does_not_read_as_one(report, said):
    assert alerts._cause(report) == said


def test_what_is_broken_ends_as_a_sentence_before_the_next_one(world):
    world.open(what="Checkout latency is above 4 s for customers in the EU")
    [(_who, said)] = world.told()
    assert "in the EU. Reply so I know you saw this." in said


def test_a_reason_goes_on_from_yours():
    assert alerts._reason("You made the last 3 changes. ") == "you made the last 3 changes"
    assert alerts._reason("Dana Fox says you built it") == "Dana Fox says you built it"


@pytest.mark.parametrize("answer, told", [("SERIOUS", ["ada"]), ("NORMAL", []), ("UNSURE", []), ("", [])])
def test_what_the_summary_could_not_judge_is_asked_once_more_at_the_start(world, monkeypatch, answer, told):
    asked = []
    monkeypatch.setattr(alerts, "_ask", lambda user_id, question: asked.append(question) or answer)
    world.open(level="UNSURE", what="No order was processed for 20 minutes")
    assert [who for who, _said in world.told()] == told
    assert "How serious" in asked[0] and "No order was processed" in asked[0]


def test_a_summary_that_never_ran_asks_nothing(world, monkeypatch):
    monkeypatch.setattr(alerts, "_ask", lambda *_: pytest.fail("asked"))
    world.open(level="UNSURE", what="")


def test_an_alert_of_auroras_own_is_kept_under_what_it_watches_and_told_at_once_when_serious(world):
    own = dict(alert_title="Aurora monitor payments-api: SERIOUS nearly all requests fail", service="unknown",
               source_type="monitor", monitor={"action_id": "m1", "name": "payments-api"})
    world.open(level="UNSURE", what="Payments fail.", severity="critical", **own)
    assert json.loads(world.records["i1"])["service"] == "payments-api"
    assert world.told()
    world.open("i2", level="UNSURE", what="Payments are slow.", severity="medium", **{**own, "monitor": {"action_id": "m2", "name": "payments-api"}})
    assert not world.told()


def _flaps(world, hours, new_incident, **more):
    """An alert that fires every 15 minutes, its cause found 10 minutes later: who was messaged, and when, in minutes."""
    from datetime import datetime, timezone

    start, heard = world.now, []
    for minute in range(hours * 60):
        key = "i%d" % (minute // 15 if new_incident else 0)
        if minute % 15 == 0:
            world.open(key, alert_fired_at=datetime.fromtimestamp(world.now, timezone.utc), **more)
        if minute % 15 == 10:
            alerts.concluded("u1", {"incident_id": key, **REPORT})
            world.data["aurora_status"] = "complete"
        heard += [((world.now - start) / 60, who, said) for who, said in world.told()]
        world.later(1)
    return heard


@pytest.mark.parametrize("new_incident", [True, False])  # Datadog opens one each time, Grafana keeps one
@pytest.mark.parametrize("person, slack", [("ada", True), ("linus", True), ("linus", False)])
def test_eight_hours_of_flapping_is_a_handful_of_messages_even_when_it_is_down(world, new_incident, person, slack):
    world.slack = slack
    heard = _flaps(world, 8, new_incident, named=person)
    alerts_at = [heard[0][0], *(at for at, _who, said in heard if "keeps coming back" in said)]
    assert [round(at / 60) for at in alerts_at] == [0, 1, 3, 7]  # 1 hour later, then 2, then every 4
    assert len(heard) <= 12 and {who for _at, who, _said in heard} == {person}
    assert "I'll wait at least 2 hours" in next(said for _at, _who, said in heard if "keeps coming back" in said)


def test_one_that_came_back_and_is_still_broken_is_told_when_its_turn_comes(world):
    world.open()
    world.status["i1"] = "resolved"
    world.later(10)
    world.open("i2")
    world.open("i3", level="SERIOUS", what="Some checkouts fail.", alert_title=DOWN)
    world.told()
    world.later(49)
    assert world.told() == []
    world.later(2)
    [(who, said)] = world.told()
    assert who == "ada" and "1) Checkout is down for everyone. 2) Some checkouts fail." in said  # neither is lost
    world.later(16)
    assert [said.startswith("Second text") for _who, said in world.told()] == [True]
    world.later(40)
    assert world.told() == []


@pytest.mark.parametrize("quieted", ["muted", "acknowledged", "resolved"])
def test_a_repeat_that_someone_dealt_with_is_not_told(world, quieted):
    monitor = "7b0f7a52-3a2e-4c5e-9d0f-0d8f5a7c1b11"
    world.monitors[monitor] = {"monitor": True}
    world.open(monitor={"action_id": monitor, "name": "db"})
    world.status["i1"] = "resolved"
    world.later(10)
    world.open("i2", monitor={"action_id": monitor, "name": "db"})
    world.told()
    if quieted == "muted":
        del world.monitors[monitor]
    elif quieted == "acknowledged":
        world.acknowledged.add("i2")
    else:
        world.status["i2"] = "resolved"
    world.later(100)
    assert world.told() == []


@pytest.mark.parametrize("title, level, told", [
    ("High CPU on web-2", "SERIOUS", True), ("High CPU on web-1", "DOWN", True), ("High CPU on web-1", "SERIOUS", False)])
def test_another_alert_or_a_worse_one_does_not_wait(world, title, level, told):
    world.open(level="SERIOUS", alert_title="High CPU on web-1")
    world.later(16)
    world.now += 1000
    world.told()
    world.open("i2", level=level, alert_title=title)
    assert bool(world.told()) is told


def test_who_was_never_reached_did_not_hear_of_it(world):
    world.dead = {"ada"}
    world.open()
    world.told()
    world.dead = set()
    world.now += 1000
    world.open("i2")
    assert "ada" in [who for who, _said in world.told()]


def test_someone_it_is_passed_on_to_does_not_wait(world):
    for n, named in enumerate(("linus", "linus", "ada")):
        world.open("i%d" % n, named=named)
        world.now += 3700
    world.now -= 3600
    world.told()
    alerts.name_person("u1", ["i2"], "linus", True, "", texter="ada")
    assert "linus" in [who for who, _said in world.told()]


def _at(world):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(world.now, timezone.utc)


@pytest.mark.parametrize("hours, searched", [(2, False), (72, True)])
def test_an_incident_that_fires_again_is_told_again(world, hours, searched):
    first = _at(world)
    world.open(alert_fired_at=first)
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    world.now += hours * 3600
    world.told()
    world.open(alert_fired_at=first, aurora_status="complete")  # delivered again: the same firing
    assert world.told() == []
    runs = []
    world.routing.side_effect = lambda *a, **k: runs.append(1) or True
    world.open(alert_fired_at=_at(world), aurora_status="complete", what="Checkout is down again.", alert_title=DOWN)
    [(who, said)] = world.told()
    assert who == "ada" and "Checkout is down again." in said and "finding the cause" in said and bool(runs) is searched
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert "The cause: Disk was full." in world.told()[0][1]


def test_firing_again_soon_leaves_the_last_message_as_it_is_until_their_turn(world):
    world.open(alert_fired_at=_at(world))
    world.now += 480
    world.told()
    world.open(alert_fired_at=_at(world), what="Checkout is down again.")
    assert world.told() == [] and [incident for incident, _what in alerts.incidents_of(ADA)] == ["i1"]
    alerts.concluded("u1", {"incident_id": "i1", **REPORT})
    assert "The cause: Disk was full." in world.told()[0][1]
    world.later(8)
    assert world.told()[0][1].startswith("Second text: ")
    world.data["aurora_status"] = "complete"
    world.later(45)
    [(who, said)] = world.told()
    assert who == "ada" and said.startswith("Checkout is down again.") and said.endswith("The cause: Disk was full.")


@pytest.mark.parametrize("change", ["over", "off", "note", "level"])
def test_firing_again_is_not_told_when_it_is_over_or_they_do_not_want_it(world, change):
    world.open(alert_fired_at=_at(world))
    world.later(16)
    world.told()
    world.open(alert_fired_at=_at(world), level="NORMAL" if change == "level" else "DOWN")
    if change == "over":
        world.status["i1"] = "resolved"
    elif change == "off":
        world.on = False
    elif change == "note":
        world.answer, world.notes["ada"] = "SLACK", ("Do not text me about checkout.", None)
    world.later(50)
    assert world.told() == []
    assert "refired" not in json.loads(world.records["i1"])


@pytest.mark.parametrize("texted", [True, False])
def test_only_a_text_asks_for_an_answer_by_text(monkeypatch, texted):
    from connectors.slack_connector import client
    from services.detection import access
    from utils.notifications import text_routing

    sent = []
    monkeypatch.setattr(dispatcher, "send_text_to_numbers", lambda phones, body: texted and not sent.append(body))
    monkeypatch.setattr(client, "get_slack_client_for_user", lambda user_id: MagicMock())
    monkeypatch.setattr(text_routing, "_slack_id", lambda slack, person: "U1")
    monkeypatch.setattr(access, "message_slack_user", lambda user_id, to, body: sent.append(body) or "ts")
    monkeypatch.setattr(alerts.store, "recall", lambda key: None)
    ada, items = _person("ada", "Ada", ["+1"]), [("i1", {"what": DOWN, "cause": "x."}, {"why": "I think this is yours", "tries": 1, "again": 0})]
    said, incident = alerts._message(ada, "due", items)
    assert alerts._send("u1", ada, said, incident, in_slack=alerts._message({**ada, "phones": []}, "due", items)[0]) == (
        "text" if texted else "slack")
    assert ("reply with whose it is" in sent[0]) is texted and "I think this is yours" in sent[0]
