"""manage_alert: who may do what, what a change asks first, and when Aurora may quiet an alert by itself."""
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from chat.backend.agent.tools import alert_tool as tool
from services.actions.monitor_verdict import MUTED_BY, MUTED_UNTIL
from services.alert_sources import change

MONITOR = "7b0f7a52-3a2e-4c5e-9d0f-0d8f5a7c1b11"
QUIET_ENOUGH = [("medium", "checkout", False)] * 5


def _in(**when):
    return (datetime.now(timezone.utc) + timedelta(**when)).isoformat()


@pytest.fixture
def rig(monkeypatch):
    from services.actions import coverage_scan_action, monitor_checks
    from utils.auth import command_gate, connector_access, enforcer

    r = SimpleNamespace(code="USER_DECLINED", role=True, guest=None, yes=True, asked=[], sql=[], audit=[], firings=[], scan_on=True,
                        state=SimpleNamespace(trigger_metadata={}, is_background=False, mode="agent"),
                        monitor={"id": MONITOR, "name": "checkout", "instructions": "People can pay.", "enabled": True,
                                 "trigger_config": {"monitor": True, "interval_seconds": 86400}})
    cur = MagicMock(rowcount=1)
    cur.execute.side_effect = lambda sql, params=(): r.sql.append((sql, params))
    cur.fetchone.return_value = ("alert_scan",)
    cur.fetchall.side_effect = lambda: r.firings

    @contextmanager
    def cursor(user_id):
        yield cur, "org-1"

    monkeypatch.setattr(tool, "_cursor", cursor)
    monkeypatch.setattr(tool, "is_on", lambda cur, org: r.scan_on)
    monkeypatch.setattr(monitor_checks, "load_action", lambda cur, org, action_id: r.monitor)
    monkeypatch.setattr(coverage_scan_action, "start_after_prediscovery", lambda user, trigger: True)
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *a: r.role)
    monkeypatch.setattr(connector_access, "pinned_roles", lambda: r.guest)
    monkeypatch.setattr(connector_access, "may_use", lambda user, connector: True)
    monkeypatch.setattr(command_gate, "gate_action", lambda **k: r.asked.append(k["summary"]) or SimpleNamespace(
        allowed=r.yes, block_reason="not allowed by user", code=r.code))
    monkeypatch.setitem(sys.modules, "chat.backend.agent.tools.cloud_tools", SimpleNamespace(get_state_context=lambda: r.state))
    monkeypatch.setitem(sys.modules, "routes.audit_routes", SimpleNamespace(record_audit_event=lambda *a: r.audit.append(a)))
    monkeypatch.setattr(tool.deletions, "note_monitor", lambda *a: None)
    r.call = lambda op, **k: json.loads(tool.manage_alert(op, user_id="u1", **k))
    return r


def _as_scan(rig):
    rig.state.trigger_metadata, rig.state.is_background = {"source": "action", "action_id": "a", "trigger": "schedule"}, True


# --- who -----------------------------------------------------------------------------------------

def test_a_viewer_a_guest_and_teams_are_refused(rig):
    rig.role = False
    assert "editor role" in rig.call("mute", alert_id=MONITOR, until=_in(days=1))["error"]
    rig.role, rig.guest = True, frozenset({"viewer"})
    assert "editor role" in rig.call("create", asset="a", watch="b")["error"]
    rig.guest, rig.state.trigger_metadata = None, {"source": "teams"}
    assert "editor role" in rig.call("create", asset="a", watch="b")["error"]


@pytest.mark.parametrize("op, kind, allowed", [
    ("create", "scan", True), ("quiet", "scan", True), ("mute", "scan", False), ("delete", "scan", False),
    ("change", "scan", False), ("quiet", "person", False), ("mute", "person", True),
    ("create", "aurora", False), ("mute", "aurora", False), ("scan", "aurora", False),
])
def test_the_scan_makes_and_quiets_and_a_person_does_the_rest(rig, op, kind, allowed):
    if allowed:
        tool._allow(MagicMock(), "u1", "org-1", kind, op, "aurora")
    else:
        with pytest.raises(tool.IntrospectionError, match="Only"):
            tool._allow(MagicMock(), "u1", "org-1", kind, op, "aurora")


@pytest.mark.parametrize("meta, background, system_key, kind", [
    ({}, False, None, "person"), ({"source": "slack"}, True, None, "person"),
    ({"source": "chat_messages_route"}, True, None, "person"), ({}, True, None, "aurora"),
    ({"source": "prediscovery", "trigger": "manual"}, True, None, "aurora"),
    ({"source": "action", "action_id": "a"}, True, "alert_scan", "scan"),
    ({"source": "action", "action_id": "a"}, True, None, "aurora"),
])
def test_whose_run_it_is(rig, meta, background, system_key, kind):
    rig.state.trigger_metadata, rig.state.is_background = meta, background
    cur = MagicMock()
    cur.fetchone.return_value = (system_key,)
    assert tool._run_kind(cur, "org-1") == kind


def test_while_the_switch_is_off_the_scan_does_nothing_and_a_person_still_makes_an_alert(rig, monkeypatch):
    rig.scan_on = False
    monkeypatch.setattr(tool, "_create", lambda *a: {"status": "created", "alert_id": "x"})
    assert "off for this organization" in rig.call("scan")["error"]
    assert rig.call("create", asset="a", watch="b")["status"] == "created"
    _as_scan(rig)
    assert "off for this organization" in rig.call("create", asset="a", watch="b")["error"]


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


def test_a_mute_says_what_and_until_when_and_is_the_persons(rig):
    end = _in(days=2)
    assert rig.call("mute", alert_id=MONITOR, until=end)["status"] == "done"
    assert rig.asked[0].startswith("Mute the Aurora alert 'checkout' until ")
    assert json.loads(rig.sql[-1][1][0]) == {MUTED_UNTIL: end, MUTED_BY: "person"}


@pytest.mark.parametrize("op, more", [("mute", {"until": _in(days=1)}), ("change", {"watch": "y"}), ("delete", {}), ("unmute", {})])
def test_ask_mode_makes_alerts_and_changes_none(rig, op, more):
    rig.state.mode = "ask"
    for source, one in (("aurora", MONITOR), ("datadog", "7")):
        assert "Agent mode" in rig.call(op, source=source, alert_id=one, **more)["error"]
    assert rig.asked == [] and not any(sql.startswith(("DELETE", "UPDATE")) for sql, _ in rig.sql)


# --- Aurora quiets by itself -----------------------------------------------------------------------

@pytest.mark.parametrize("firings, why", [
    (QUIET_ENOUGH[:4], "fired 4 times"),
    (QUIET_ENOUGH[:4] + [("medium", "checkout", True)], "someone acted on 1"),
    (QUIET_ENOUGH[:4] + [("critical", "checkout", False)], "serious"),
])
def test_what_it_leaves_alone(rig, firings, why):
    _as_scan(rig)
    rig.firings = firings
    assert why in rig.call("quiet", alert_id=MONITOR)["error"]


def test_it_mutes_as_aurora_asks_nobody_and_leaves_a_mute_alone(rig):
    _as_scan(rig)
    rig.firings = QUIET_ENOUGH
    assert rig.call("quiet", alert_id=MONITOR)["status"] == "done"
    assert rig.asked == [] and json.loads(rig.sql[-1][1][0])[MUTED_BY] == "aurora"
    rig.monitor["trigger_config"][MUTED_UNTIL] = _in(days=1)
    assert "muted already" in rig.call("quiet", alert_id=MONITOR)["error"]


@pytest.mark.parametrize("priority, studied, muted, service, done", [
    (None, True, False, "checkout", True), (1, True, False, "checkout", False), (None, False, False, "checkout", False),
    (None, True, True, "checkout", False), (None, True, False, "unknown", False),
])
def test_a_datadog_alert_only_while_auroras_own_watches_the_service(rig, monkeypatch, priority, studied, muted, service, done):
    from services.actions import monitor_study

    _as_scan(rig)
    applied = []
    theirs = SimpleNamespace(name="the Datadog alert 'Slow'", monitor={"name": "Slow", "priority": priority},
                             only=lambda service: applied.append(service), apply=lambda end: applied.append(end))
    monkeypatch.setattr(change, "Datadog", lambda *a: theirs)
    monkeypatch.setattr(monitor_study, "saved_study", lambda user, action: "studied" if studied else None)
    monkeypatch.setattr(tool, "_monitor_on", lambda cur, org, asset: rig.monitor if asset else None)
    rig.firings = [("critical", service, False)] * 5
    if muted:
        rig.monitor["trigger_config"][MUTED_UNTIL] = _in(days=2)
    assert (rig.call("quiet", source="datadog", alert_id="7").get("status") == "done") is done
    assert applied[:1] == (["checkout"] if done else []) and len(applied) == (2 if done else 0)


# --- against Postgres --------------------------------------------------------------------------------

def _org(cur):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, org, org))
    cur.execute("INSERT INTO users (id, email, password_hash, name, org_id, role) VALUES (%s, %s, 'x', 't', %s, 'admin')",
                (user, user + "@example.com", org))
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    return org, user


def test_one_alert_per_service_and_at_most_ten_a_scan(db_session):
    cur = db_session.cursor()
    org, user = _org(cur)
    first = tool._create(cur, org, user, "scan", "checkout", "People can pay.")
    again = tool._create(cur, org, user, "scan", " Checkout ", "People can pay.")
    assert first["status"] == "created" and (again["status"], again["alert_id"], again["on"]) == ("exists", first["alert_id"], True)
    for n in range(tool.MAX_NEW_PER_RUN - 1):
        assert tool._create(cur, org, user, "scan", "service-%d" % n, "It answers.")["status"] == "created"
    with pytest.raises(tool.IntrospectionError, match="made its 10"):
        tool._create(cur, org, user, "scan", "one more", "It answers.")
    assert tool._create(cur, org, user, "person", "one more", "It answers.")["status"] == "created"


def test_which_firings_count(db_session):
    """Since the switch was turned on, since the last quiet, and whether a person did anything in one."""
    cur, action = db_session.cursor(), str(uuid.uuid4())
    org, user = _org(cur)
    cur.execute("INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, mode, system_key, updated_at) "
                "VALUES (%s, %s, 'Alert Scan', 'x', 'on_schedule', 'ask', 'alert_scan', NOW() - INTERVAL '10 days')", (org, user))
    cur.execute("INSERT INTO actions (id, org_id, created_by, name, instructions, trigger_type, trigger_config, mode) "
                "VALUES (%s, %s, %s, 'checkout', 'x', 'on_schedule', '{\"monitor\": true}', 'ask')", (action, org, user))
    incidents = []
    for days in (12, 5, 4, 3):  # the first is from before the switch
        cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, alert_title, status, started_at) "
                    "VALUES (%s, %s, 'monitor', %s, 't', 'analyzed', NOW() - %s * INTERVAL '1 day') RETURNING id",
                    (user, org, days, days))
        incidents.append(cur.fetchone()[0])
        cur.execute("INSERT INTO action_runs (action_id, org_id, user_id, status, incident_id, trigger_context) "
                    "VALUES (%s, %s, %s, 'success', %s, '{\"opened_incident\": true}')", (action, org, user, incidents[-1]))

    def acted():
        cur.execute(tool._FIRINGS_SQL + tool._BY["aurora"], {
            "org": org, "days": 14, "scan": "alert_scan", "source": "aurora", "id": action, "name": ""})
        return [row[2] for row in cur.fetchall()]

    def chat(incident, *senders):
        cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title, incident_id, started_by_aurora, messages) "
                    "VALUES (%s, %s, %s, 't', %s, TRUE, %s)",
                    (str(uuid.uuid4()), user, org, incident, json.dumps([{"sender": s} for s in senders])))

    assert acted() == [False] * 3
    chat(incidents[1], "user", "user", "bot")  # the investigation itself
    assert acted() == [False] * 3
    chat(incidents[2], "user", "bot", "user")  # someone wrote after its answer
    assert sorted(acted()) == [False, False, True]
    cur.execute("INSERT INTO audit_log (org_id, user_id, action, resource_type, resource_id, created_at) "
                "VALUES (%s, %s, 'alert_quiet', 'aurora', %s, NOW() - INTERVAL '3.5 days')", (org, user, action))
    assert acted() == [False]


# --- beside the other ways in: by text, and the most likely person ----------------------------------

def test_by_text_every_change_waits_and_a_delete_takes_the_alerts_name(rig, monkeypatch):
    from utils.auth import waiting_yes

    monkeypatch.setattr(tool, "_monitor_on", lambda *a: None)
    rig.call("create", asset="search", watch="Search works.")
    assert rig.asked == []  # in the web app and Slack making one asks nobody
    rig.state.mode, rig.yes = "confirm", False
    monkeypatch.setattr(waiting_yes, "_state", lambda: rig.state)
    rig.call("create", asset="search", watch="Search works.")
    rig.call("scan")
    rig.monitor["name"] = "Bob's shop"
    rig.call("delete", alert_id=MONITOR)
    assert rig.asked[0] == "Make an alert on 'search': Search works." and "Alert Scan" in rig.asked[1]
    assert not any(sql.startswith("DELETE") for sql, _ in rig.sql) and sum("INSERT" in sql for sql, _ in rig.sql) == 1
    assert waiting_yes._plain(waiting_yes._type_back(rig.asked[2])) == waiting_yes._plain("Bob's shop")


def test_a_chat_a_token_asked_to_read_only_makes_no_alert(rig, monkeypatch):
    from utils.auth import command_gate

    monkeypatch.setattr(command_gate, "_told_by_token", lambda mode: mode == "ask")
    assert "read only" in rig.call("create", asset="search", watch="Search works.")["error"]
    assert "alerts" in rig.call("list")


def test_an_alert_someone_was_told_is_serious_is_left_alone(rig):
    _as_scan(rig)
    rig.firings = QUIET_ENOUGH[:4] + [("told", "checkout", False)]
    assert "someone was told" in rig.call("quiet", alert_id=MONITOR)["error"]


def test_answering_the_alert_text_counts_as_acting(db_session):
    cur, action = db_session.cursor(), str(uuid.uuid4())
    org, user = _org(cur)
    cur.execute("INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, mode, system_key, updated_at) "
                "VALUES (%s, %s, 'Alert Scan', 'x', 'on_schedule', 'ask', 'alert_scan', NOW() - INTERVAL '10 days')", (org, user))
    cur.execute("INSERT INTO actions (id, org_id, created_by, name, instructions, trigger_type, trigger_config, mode) "
                "VALUES (%s, %s, %s, 'checkout', 'x', 'on_schedule', '{\"monitor\": true}', 'ask')", (action, org, user))
    for number, alert in enumerate(({"level": "NORMAL", "people": {"u": {}}, "not_theirs": []},
                                    {"level": "SERIOUS", "people": {"u": {"answered": True}}, "not_theirs": []},
                                    {"level": "UNSURE", "people": {}, "not_theirs": ["u"]})):
        cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, alert_title, status, started_at, person_alert) "
                    "VALUES (%s, %s, 'monitor', %s, 't', 'analyzed', NOW() - %s * INTERVAL '1 day', %s) RETURNING id",
                    (user, org, number, 3 - number, json.dumps(alert)))
        cur.execute("INSERT INTO action_runs (action_id, org_id, user_id, status, incident_id, trigger_context) "
                    "VALUES (%s, %s, %s, 'success', %s, '{\"opened_incident\": true}')", (action, org, user, cur.fetchone()[0]))
    cur.execute(tool._FIRINGS_SQL + tool._BY["aurora"] + " ORDER BY i.started_at", {
        "org": org, "days": 14, "scan": "alert_scan", "source": "aurora", "id": action, "name": ""})
    assert [(row[0] == "told", row[2]) for row in cur.fetchall()] == [(False, False), (True, True), (False, True)]
