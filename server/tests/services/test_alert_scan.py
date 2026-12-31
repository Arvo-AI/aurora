"""The Alert Scan built-in: on for a new organization, off for one that was there, and what follows from it."""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from flask import Flask

from routes.actions import actions_routes as routes
from services.actions import monitor_verdict as mv, scheduler, system_actions
from services.actions.alert_scan_action import SYSTEM_KEY, is_on, marks_serious
from services.alert_sources import change


def _in(**when):
    return (datetime.now(timezone.utc) + timedelta(**when)).isoformat()


def _org(cur, age="0 hours", creator_age="0 hours"):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO users (id, email, password_hash, name, role, created_at) "
                "VALUES (%s, %s, 'x', 't', 'admin', NOW() - %s::interval)", (user, user + "@example.com", creator_age))
    cur.execute("INSERT INTO organizations (id, name, slug, created_by, created_at) "
                "VALUES (%s, %s, %s, %s, NOW() - %s::interval)", (org, org, org, user, age))
    cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (org, user))
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    return org, user


@pytest.fixture(autouse=True)
def _version(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


@pytest.mark.parametrize("org_age, creator_age, on", [
    ("0 hours", "0 hours", True), ("60 days", "60 days", False),
    ("0 hours", "60 days", False),  # someone here before moves what they have into an organization made now
])
def test_it_is_on_only_for_an_organization_new_to_aurora(db_session, monkeypatch, org_age, creator_age, on):
    monkeypatch.setattr(system_actions, "SYSTEM_ACTIONS", [
        {"system_key": SYSTEM_KEY, "name": "Alert Scan", "description": "", "trigger_type": "on_schedule",
         "trigger_config": {}, "mode": "ask", "new_orgs_only": True}])
    cur, (org, user) = db_session.cursor(), _org(db_session.cursor(), org_age, creator_age)
    for _ in range(2):  # seeding again, as every start of the server does, changes nothing
        system_actions.seed_system_actions_with_cursor(cur, org, user)
        cur.execute("SELECT enabled FROM actions WHERE org_id = %s AND system_key = %s", (org, SYSTEM_KEY))
        assert cur.fetchall() == [(on,)]


@pytest.mark.parametrize("admin", [True, False])
def test_only_an_admin_turns_it_on_and_then_the_first_look_starts(monkeypatch, admin):
    started = []
    monkeypatch.setattr(routes, "db_pool", MagicMock())
    monkeypatch.setattr(routes, "is_valid_uuid", lambda value: True)
    monkeypatch.setattr(routes, "_alert_scan_org", lambda action: "org-1")
    monkeypatch.setattr(routes, "_user_is_org_admin", lambda user, org: admin)
    monkeypatch.setattr(routes, "_get_action_response", lambda action: ("ok", 200))
    monkeypatch.setattr(routes, "start_after_prediscovery", lambda user, trigger: started.append(trigger))
    with Flask(__name__).test_request_context("/", json={"enabled": True}):
        assert routes.update_action.__wrapped__("u1", "a1")[1] == (200 if admin else 403)
    assert started == (["manual"] if admin else [])


def test_the_switch_is_what_the_code_looks_at(db_session, monkeypatch):
    cur = db_session.cursor()
    org, user = _org(cur)
    cur.execute("INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, mode, system_key, enabled) "
                "VALUES (%s, %s, 'Alert Scan', 'x', 'on_schedule', 'ask', %s, FALSE) RETURNING id", (org, user, SYSTEM_KEY))
    action = cur.fetchone()[0]
    pool = MagicMock()
    pool.get_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cur
    monkeypatch.setattr(routes, "db_pool", pool)
    assert routes._alert_scan_org(str(action)) == org and routes._alert_scan_org(str(uuid.uuid4())) is None
    assert not is_on(cur, org) and not marks_serious(cur, org, {}) and marks_serious(cur, org, {"muted_by": "aurora"})
    cur.execute("UPDATE actions SET enabled = TRUE WHERE id = %s", (action,))
    assert is_on(cur, org) and marks_serious(cur, org, {})
    monkeypatch.setenv("MONITORING_VERSION", "legacy")
    assert not is_on(cur, org)


@pytest.mark.parametrize("said, serious", [
    ("SERIOUS customers cannot pay", True), ("(SERIOUS) customers cannot pay", True), ("- SERIOUS: down", True),
    ("Serious: customers cannot pay", True), ("Serious replication lag", False), ("Seriously slow", False),
    ("the queue is slow", False), (None, False),
])
def test_what_counts_as_serious(said, serious):
    assert mv.is_serious(said) is serious


def test_whose_mute_holds_back_a_serious_problem():
    ours, theirs = ({mv.MUTED_UNTIL: _in(days=1), mv.MUTED_BY: who} for who in ("aurora", "person"))
    assert mv.holds_back(ours, "the queue is slow") and not mv.holds_back(ours, "SERIOUS customers cannot pay")
    assert mv.holds_back(theirs, "SERIOUS customers cannot pay")
    assert "SERIOUS" not in "\n".join(mv.monitor_prompt_lines())
    assert "SERIOUS" in "\n".join(mv.monitor_prompt_lines(True))
    assert "muted" not in "\n".join(mv.monitor_prompt_lines(True)) and "muted" in "\n".join(mv.monitor_prompt_lines(True, True))


def test_payments_that_all_fail_are_serious_without_proof_from_other_numbers():
    said = " ".join(mv.monitor_prompt_lines(True, True))
    assert "fails for all or most of its requests is SERIOUS by itself" in said
    assert "If you cannot tell whether customers feel it, it is SERIOUS" in said


@pytest.mark.parametrize("end", [_in(hours=-1), "never", None, "2099-01-01T00:00:00+00:00"])
def test_a_mute_that_ended_cannot_be_read_or_would_never_end_holds_nothing_back(end):
    assert not mv.is_muted({mv.MUTED_UNTIL: end})


def test_a_mute_by_the_api_ends_within_7_days_and_is_the_persons():
    saved = {"monitor": True, "interval_seconds": 600, mv.MUTED_UNTIL: _in(hours=1), mv.MUTED_BY: "aurora"}
    sent = routes._schedule_config(routes._keep_saved_mark({mv.MUTED_UNTIL: "2999-01-01T00:00:00Z"}, saved), 600)
    assert sent[mv.MUTED_BY] == "person" and sent[mv.MUTED_UNTIL] <= _in(days=7)
    # An update about something else keeps the mute, and whose it is.
    kept = routes._schedule_config(routes._keep_saved_mark({"notify_maker": "off"}, saved), 600)
    assert (kept[mv.MUTED_BY], kept[mv.MUTED_UNTIL]) == ("aurora", saved[mv.MUTED_UNTIL])


@pytest.mark.parametrize("ended, last_run, due", [(-5, -60, True), (5, -60, False), (-60, -5, False), (-5, None, False)])
def test_a_monitor_looks_again_once_when_its_mute_ends(ended, last_run, due):
    now = datetime.now(timezone.utc)
    last = None if last_run is None else now + timedelta(minutes=last_run)
    assert scheduler._mute_ended((now + timedelta(minutes=ended)).isoformat(), last, now) is due


# --- Datadog and PagerDuty -------------------------------------------------------------------------

@pytest.mark.parametrize("query, critical, ok", [
    ("avg(last_5m):avg:cpu{*} > 80", 80, True), ("avg(last_5m):avg:cpu{*} >= 8e1", 80, True),
    ("avg(last_5m):avg:cpu{*} > 80", 90, False), ("avg(last_5m):anomalies(avg:cpu{*}) >= 1", None, False),
])
def test_a_threshold_is_changed_in_both_places_or_not_at_all(query, critical, ok):
    monitor = {"query": query, "options": {"thresholds": {"critical": critical, "warning": 60} if critical else {}}}
    if not ok:
        with pytest.raises(change.Refused):
            change._with_threshold(monitor, 95.0)
        return
    new = change._with_threshold(monitor, 95.0)
    assert new["query"].endswith("95.0") and new["options"]["thresholds"] == {"critical": 95.0, "warning": 60}


@pytest.mark.parametrize("multi, query, scope", [
    (False, "avg(last_5m):avg:lat{*} > 1", "*"), (True, "avg(last_5m):avg:lat{service:pay} by {host} > 1", "*"),
    (True, "avg(last_5m):avg:lat{env:prod} by {service,host} > 1", "service:pay"), (True, "avg(last_5m):avg:lat{*} by {host} > 1", None),
    (True, "avg(last_5m):avg:lat{service:pay OR service:cart} by {host} > 1", None),
    (True, "avg(last_5m):avg:lat{service:pay-api} by {host} > 1", None), (True, "avg(last_5m):avg:lat{!service:pay} by {host} > 1", None),
])
def test_quieting_one_service_does_not_mute_the_others(multi, query, scope):
    monitor, _ = _datadog("mute", {})
    monitor.monitor = {"multi": multi, "query": query}
    if scope is None:
        with pytest.raises(change.Refused, match="more than pay"):
            monitor.only("pay")
    else:
        monitor.only("pay")
        assert monitor.scope == scope


def _datadog(op, answers):
    monitor, calls = change.Datadog.__new__(change.Datadog), []
    monitor.op, monitor._path, monitor.scope, monitor._change = op, "/api/v1/monitor/7", "*", {"query": "new"}
    monitor.monitor = {"query": "x > 80", "options": {}}
    monitor._call = lambda method, path, *_, **__: calls.append((method, path)) or answers.get((method, path), {})
    return monitor, calls


def test_a_threshold_someone_changed_meanwhile_is_left_alone():
    monitor, calls = _datadog("change", {("GET", "/api/v1/monitor/7"): {"query": "x > 200", "options": {}}})
    with pytest.raises(change.Refused, match="meanwhile"):
        monitor.apply(None)
    assert [method for method, _ in calls] == ["GET"]


def test_a_new_mute_replaces_auroras_last_one_and_leaves_a_persons():
    held = {("GET", "/api/v2/monitor/7/downtime_matches"): {"data": [{"id": "ours"}, {"id": "theirs"}]},
            ("GET", "/api/v2/downtime/ours"): {"data": {"attributes": {"message": change.MADE_BY}}},
            ("GET", "/api/v2/downtime/theirs"): {"data": {"attributes": {"message": "deploy"}}}}
    monitor, calls = _datadog("mute", held)
    monitor.apply(datetime.now(timezone.utc) + timedelta(hours=1))
    assert [c for c in calls if c[0] != "GET"] == [("DELETE", "/api/v2/downtime/ours"), ("POST", "/api/v2/downtime")]
    monitor, calls = _datadog("unmute", held)
    with pytest.raises(change.Refused, match="someone set in Datadog"):
        monitor.apply(None)


def test_a_pagerduty_mute_that_fails_halfway_says_what_was_done():
    incident = change.PagerDuty.__new__(change.PagerDuty)
    incident.op, incident._path = "mute", "/incidents/P1"

    def call(method, path, **_):
        if path.endswith("/snooze"):
            raise change.Refused("PagerDuty refused: 500")

    incident._call = call
    with pytest.raises(change.Refused, match="acknowledged, but not muted"):
        incident.apply(datetime.now(timezone.utc) + timedelta(hours=1))


def test_what_a_datadog_recovery_closes(db_session):
    """Its own incident: not another monitor's, another host's, a newer one, or one holding another alert."""
    from routes.datadog import tasks

    cur, (org, user), ids = db_session.cursor(), _org(db_session.cursor()), {}
    for n, (name, title, alert, minutes, other) in enumerate([
        ("its own", "[Triggered on {host:a}] Errors", "1", 30, None), ("other monitor", "[Triggered on {host:a}] Errors", "2", 30, None),
        ("other host", "[Triggered on {host:b}] Errors", "1", 30, None), ("newer", "[Triggered on {host:a}] Errors", "1", 1, None),
        ("holds another", "[Triggered on {host:a}] Errors", "1", 30, "[Triggered on {host:b}] Errors"),
    ]):
        cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, alert_title, status, started_at, "
                    "alert_metadata) VALUES (%s, %s, 'datadog', %s, %s, 'analyzed', NOW() - %s * INTERVAL '1 minute', "
                    "jsonb_build_object('alertId', %s::text)) RETURNING id", (user, org, n, title, minutes, alert))
        ids[cur.fetchone()[0]] = name
        for held in (title, other):
            if held:
                cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id, alert_title, "
                            "correlation_strategy, correlation_score) SELECT %s, %s, max(id::text)::uuid, 'datadog', 1, %s, 'primary', 1 "
                            "FROM incidents WHERE source_alert_id = %s AND org_id = %s", (user, org, held, n, org))
    at = datetime.now(timezone.utc) - timedelta(minutes=10)
    closed = tasks._close_recovered(cur, user, org, "[Recovered on {host:a}] Errors", "1", at)
    assert [ids[i] for i in closed] == ["its own"]
    # With no monitor id and no time in the payload, the title decides.
    closed = tasks._close_recovered(cur, user, org, "[Recovered on {host:a}] Errors", None, None)
    assert sorted(ids[i] for i in closed) == ["newer", "other monitor"]


def test_an_incident_with_two_hosts_closes_when_both_recovered(db_session):
    from routes.datadog import tasks

    cur = db_session.cursor()
    org, user = _org(cur)
    cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, alert_title, status, started_at, alert_metadata) "
                "VALUES (%s, %s, 'datadog', 1, '[Triggered on {host:a}] Errors', 'analyzed', NOW() - INTERVAL '30 minutes', "
                "'{\"alertId\": \"1\"}') RETURNING id", (user, org))
    incident = cur.fetchone()[0]
    for host in "ab":
        cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id, alert_title, correlation_strategy, "
                    "correlation_score, received_at) VALUES (%s, %s, %s, 'datadog', 1, %s, 'primary', 1, NOW() - INTERVAL '30 minutes')",
                    (user, org, incident, "[Triggered on {host:%s}] Errors" % host))
    for host, closed in (("b", []), ("a", [incident])):
        title = "[Recovered on {host:%s}] Errors" % host
        cur.execute("INSERT INTO datadog_events (user_id, org_id, event_type, event_title, payload, received_at) "
                    "VALUES (%s, %s, 'monitor', %s, '{}', NOW())", (user, org, title))
        assert tasks._close_recovered(cur, user, org, title, "1", datetime.now(timezone.utc)) == closed


def test_the_message_of_a_scan_reaches_the_channel_whole(monkeypatch):
    from services.actions.alert_scan_action import NAME
    from utils.notifications import dispatcher

    said = "\n".join(["Now watched:", *("- service-%d: people can use it." % n for n in range(30)), "Quieted: disk-full, nobody acted."])
    assert len(said) > 700
    monkeypatch.setattr(dispatcher, "_fetch_action_run_details", lambda run_id, user_id: (NAME, None))
    monkeypatch.setattr(dispatcher, "_fetch_last_bot_message", lambda session_id, user_id: said)
    assert dispatcher._get_action_data("u1", {"run_id": "r"}, "s1", status="success")["result_summary"] == said
