"""DEV-1881 step 1: which monitor opened an incident, who was told, and no cards for monitor runs."""

import json
import uuid
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from services.actions import monitor_incidents
from utils.notifications import dispatcher, notified

from .slack_fakes import FakePool

INCIDENT = str(uuid.uuid4())
ACTION = uuid.UUID("11111111-1111-1111-1111-111111111111")
_T0 = datetime(2026, 12, 21, 9, 0, 0)


def _incident_row(source_type):
    return (
        uuid.UUID(INCIDENT), "u1", source_type, "investigating", "medium", "Aurora monitor: Orders: slow",
        None, "running", None, _T0, None, _T0, None, None,
        None, None, None, 1, 1, _T0,
        {}, None, None, None, None, None, 0, None,
    )


# --- monitor_of ------------------------------------------------------------------------------------

def test_monitor_of_returns_the_monitor_and_its_maker():
    cur = MagicMock()
    cur.fetchone.return_value = (ACTION, "Orders", "Watch the orders database", "maker-1", "Sam", "sam@example.com",
                                 "T1", "U1", {"interval_seconds": 3600, "monitor": True, "notify_maker": True})
    assert monitor_incidents.monitor_of(cur, INCIDENT) == {
        "action_id": str(ACTION), "name": "Orders", "instructions": "Watch the orders database",
        "maker_id": "maker-1", "maker_name": "Sam", "maker_email": "sam@example.com",
        "maker_slack_team_id": "T1", "maker_slack_user_id": "U1", "notify_maker": True,
    }
    sql, params = cur.execute.call_args.args
    assert params == (INCIDENT,)
    # Only the run that opened the incident makes it the monitor's.
    assert "trigger_context->>'opened_incident' = 'true'" in sql
    assert "a.created_by" in sql


def test_monitor_of_names_the_maker_by_email_when_the_name_is_empty():
    cur = MagicMock()
    cur.fetchone.return_value = (ACTION, "Orders", None, "maker-1", "", "sam@example.com", None, None,
                                 '{"interval_seconds": 3600, "monitor": true}')
    found = monitor_incidents.monitor_of(cur, INCIDENT)
    assert found["maker_name"] == "sam@example.com"
    assert found["instructions"] == ""
    # The option is off unless the monitor turned it on.
    assert found["notify_maker"] is False


def test_monitor_of_is_none_when_no_monitor_run_opened_it():
    cur = MagicMock()
    cur.fetchone.return_value = None
    assert monitor_incidents.monitor_of(cur, INCIDENT) is None


# --- _get_incident_data carries it -----------------------------------------------------------------

def test_a_monitors_incident_carries_its_monitor(patched_db):
    patched_db.cursor.fetchone.side_effect = [
        _incident_row("chat"),
        (ACTION, "Orders", "Watch the orders database", "maker-1", "Sam", None, None, None, {}),
    ]
    data = dispatcher._get_incident_data(INCIDENT, "u1")
    assert data["monitor"]["name"] == "Orders"
    assert data["monitor"]["maker_id"] == "maker-1"
    assert data["service"] == "unknown"


def test_a_chat_incident_no_monitor_opened_has_none(patched_db):
    patched_db.cursor.fetchone.side_effect = [_incident_row("chat"), None]
    assert dispatcher._get_incident_data(INCIDENT, "u1")["monitor"] is None


def test_an_alerts_incident_is_not_looked_up(patched_db):
    patched_db.cursor.fetchone.side_effect = [_incident_row("datadog")]
    data = dispatcher._get_incident_data(INCIDENT, "u1")
    assert data["monitor"] is None
    assert len(patched_db.executes) == 1


def test_a_failed_lookup_leaves_the_incident_as_today(patched_db):
    def execute(sql, params=None):
        if "opened_incident" in sql:
            raise RuntimeError("db down")
    patched_db.cursor.execute.side_effect = execute
    patched_db.cursor.fetchone.side_effect = [_incident_row("chat")]
    data = dispatcher._get_incident_data(INCIDENT, "u1")
    assert data["monitor"] is None
    assert data["incident_id"] == INCIDENT


# --- notified ------------------------------------------------------------------------------------

@pytest.fixture
def notified_db(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(notified, "db_pool", pool.pool)
    monkeypatch.setattr(notified, "_set_org_rls", lambda cur, org_id: None)
    return pool


def test_add_appends_one_entry_in_one_statement(notified_db):
    assert notified.add("org-1", INCIDENT, {"via": "dm", "kind": "opened", "people": ["maker-1"], "by": "code",
                                            "text": "never stored"})
    [(sql, params)] = notified_db.executes
    assert sql == ("UPDATE incidents SET notified = COALESCE(notified, '[]'::jsonb) || %s::jsonb "
                   "WHERE id = %s AND org_id = %s")
    [entry] = json.loads(params[0])
    assert params[1:] == (INCIDENT, "org-1")
    assert set(entry) == {"at", "via", "kind", "channel_id", "ts", "people", "by"}
    assert entry["via"] == "dm"
    assert entry["people"] == ["maker-1"]
    assert entry["at"]


def test_add_never_raises(notified_db):
    notified_db.cursor.execute.side_effect = RuntimeError("db down")
    assert notified.add("org-1", INCIDENT, {"via": "dm"}) is False


def test_add_reports_a_missing_incident(notified_db):
    notified_db.cursor.rowcount = 0
    assert notified.add("org-1", INCIDENT, {"via": "dm"}) is False


def test_entries_reads_the_list(notified_db):
    notified_db.cursor.fetchone.return_value = ([{"via": "dm", "kind": "cause"}],)
    assert notified.entries("org-1", INCIDENT) == [{"via": "dm", "kind": "cause"}]
    notified_db.cursor.fetchone.return_value = ('[{"via": "slack"}]',)
    assert notified.entries("org-1", INCIDENT) == [{"via": "slack"}]
    notified_db.cursor.fetchone.return_value = None
    assert notified.entries("org-1", INCIDENT) == []


def test_a_failed_read_is_none_not_an_empty_record(notified_db):
    # concluded() must tell "nothing sent yet" from "could not tell": the second must not send.
    notified_db.cursor.execute.side_effect = RuntimeError("db down")
    assert notified.entries("org-1", INCIDENT) is None


# --- cards ----------------------------------------------------------------------------------------

@pytest.fixture
def cards(monkeypatch):
    from utils.notifications import slack_notification_service, teams_notification_service

    sent = []
    monkeypatch.setattr(dispatcher, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(dispatcher, "get_org_preference", lambda org_id, key, default=None: default)
    monkeypatch.setattr(dispatcher, "_has_slack_connected", lambda user_id: True)
    monkeypatch.setattr(dispatcher, "_has_teams_connected", lambda user_id: True)
    monkeypatch.setattr(dispatcher, "_get_action_data", lambda *a, **k: {"name": "x"})
    monkeypatch.setattr(dispatcher, "_get_start_message_info", lambda *a: None)
    monkeypatch.setattr(dispatcher, "_store_start_message_info", lambda *a: None)
    for module, name in ((slack_notification_service, "send_slack_action_started_notification"),
                         (slack_notification_service, "send_slack_action_completed_notification"),
                         (teams_notification_service, "send_teams_action_started_notification"),
                         (teams_notification_service, "send_teams_action_completed_notification")):
        monkeypatch.setattr(module, name, lambda *a, _name=name, **k: sent.append(_name))
    return sent


def test_a_monitor_run_sends_no_card(cards):
    meta = {"source": "action", "action_id": "a1", "run_id": "r1", "monitor": True}
    dispatcher.notify_action_started("u1", meta, "s1")
    dispatcher.notify_action_completed("u1", meta, "s1")
    assert cards == []


def test_a_plain_action_still_sends_both(cards):
    meta = {"source": "action", "action_id": "a1", "run_id": "r1"}
    dispatcher.notify_action_started("u1", meta, "s1")
    dispatcher.notify_action_completed("u1", meta, "s1")
    assert cards == [
        "send_slack_action_started_notification", "send_teams_action_started_notification",
        "send_slack_action_completed_notification", "send_teams_action_completed_notification",
    ]


def test_a_maker_who_left_the_org_is_not_named_or_messaged():
    from services.actions.monitor_incidents import _MONITOR_OF_SQL

    assert "u.org_id = a.org_id" in " ".join(_MONITOR_OF_SQL.split())


def test_a_monitor_run_that_failed_still_reports_it(cards):
    # It opened no incident, so without the card nobody would learn the monitor is broken.
    meta = {"source": "action", "action_id": "a1", "run_id": "r1", "monitor": True}
    dispatcher.notify_action_started("u1", meta, "s1")
    dispatcher.notify_action_completed("u1", meta, "s1", status="error", error_message="no credentials")
    assert cards == ["send_slack_action_completed_notification", "send_teams_action_completed_notification"]
