"""What a mute does and when it ends, and changing an alert in Datadog or PagerDuty."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from routes.actions import actions_routes as routes
from services.actions import monitor_verdict as mv, scheduler
from services.alert_sources import change


def _in(**when):
    return (datetime.now(timezone.utc) + timedelta(**when)).isoformat()


def _org(cur):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO users (id, email, password_hash, name, role) VALUES (%s, %s, 'x', 't', 'admin')",
                (user, user + "@example.com"))
    cur.execute("INSERT INTO organizations (id, name, slug, created_by) VALUES (%s, %s, %s, %s)", (org, org, org, user))
    cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (org, user))
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    return org, user


@pytest.fixture(autouse=True)
def _version(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


@pytest.mark.parametrize("end", [_in(hours=-1), "never", None, "2099-01-01T00:00:00+00:00"])
def test_a_mute_that_ended_cannot_be_read_or_would_never_end_holds_nothing_back(end):
    assert not mv.is_muted({mv.MUTED_UNTIL: end})


def test_a_mute_by_the_api_ends_within_7_days():
    saved = {"monitor": True, "interval_seconds": 600, mv.MUTED_UNTIL: _in(hours=1)}
    sent = routes._schedule_config(routes._keep_saved_mark({mv.MUTED_UNTIL: "2999-01-01T00:00:00Z"}, saved), 600)
    assert sent[mv.MUTED_UNTIL] <= _in(days=7)
    # An update about something else keeps the mute.
    kept = routes._schedule_config(routes._keep_saved_mark({"notify_maker": "off"}, saved), 600)
    assert kept[mv.MUTED_UNTIL] == saved[mv.MUTED_UNTIL]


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


def _datadog(op, answers):
    monitor, calls = change.Datadog.__new__(change.Datadog), []
    monitor.op, monitor._path, monitor._change = op, "/api/v1/monitor/7", {"query": "new"}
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
