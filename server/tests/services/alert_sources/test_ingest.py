"""What the shared pipeline does with an event.

The flow tests replace the SQL steps with fakes. The SQL itself (dedupe, which
incidents a closing event resolves, the time it records) is pinned on Postgres
against temporary tables, and those tests skip without a server.
"""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from services.alert_sources import ingest as pipeline
from services.alert_sources.ingest import AlertEvent

USER, ORG = "user-1", "org-1"
T0 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def _event(state=pipeline.STATE_OPEN, **overrides):
    fields = dict(source="gcpmonitoring", external_id="inc-1", dedupe_key=f"inc-1:{state}", state=state,
                  title="Checkout 5xx", service="checkout", severity="high", fired_at=T0,
                  metadata={"gcp_project_id": "proj"}, payload={"incident": {"incident_id": "inc-1"}})
    fields.update(overrides)
    return AlertEvent(**fields)


@pytest.fixture
def flow(monkeypatch):
    """ingest() with every step faked; records what was called."""
    conn = MagicMock()

    @contextmanager
    def admin_connection():
        yield conn

    import utils.auth.stateless_auth as stateless_auth
    import utils.db.connection_pool as connection_pool

    monkeypatch.setattr(connection_pool, "db_pool", MagicMock(get_admin_connection=admin_connection))
    monkeypatch.setattr(stateless_auth, "set_rls_context", lambda cursor, conn, user_id, **k: ORG)
    calls = MagicMock()
    calls.conn = conn
    calls.store.return_value = 7
    calls.correlated.return_value = False
    calls.open.return_value = "incident-1"
    calls.resolve.return_value = ["incident-1"]
    calls.closed_first.return_value = False
    calls.unstarted.return_value = None
    monkeypatch.setattr(pipeline, "_store_event", calls.store)
    monkeypatch.setattr(pipeline, "_closed_before_it_opened", calls.closed_first)
    monkeypatch.setattr(pipeline, "_unstarted_incident", calls.unstarted)
    monkeypatch.setattr(pipeline, "_correlated", calls.correlated)
    monkeypatch.setattr(pipeline, "_open_incident", calls.open)
    monkeypatch.setattr(pipeline, "_resolve_incidents", calls.resolve)
    monkeypatch.setattr(pipeline, "_notify", calls.notify)
    monkeypatch.setattr(pipeline, "_start_investigation", calls.investigate)
    monkeypatch.setattr(pipeline, "_run_resolved_actions", calls.resolved_actions)
    return calls


def test_open_event_opens_an_incident_and_starts_the_investigation(flow):
    assert pipeline.ingest(USER, _event()) == pipeline.OPENED

    flow.open.assert_called_once()
    flow.investigate.assert_called_once()
    assert flow.investigate.call_args[0][1] == "incident-1"
    # The closing event finds the incident by this key.
    assert flow.investigate.call_args[0][3]["externalId"] == "inc-1"
    flow.conn.commit.assert_called_once()


def test_duplicate_delivery_does_nothing(flow):
    flow.store.return_value = None

    assert pipeline.ingest(USER, _event()) == pipeline.DUPLICATE
    for step in (flow.open, flow.resolve, flow.correlated, flow.investigate, flow.notify):
        step.assert_not_called()


def test_correlated_alert_opens_no_second_incident_and_no_second_investigation(flow):
    flow.correlated.return_value = True

    assert pipeline.ingest(USER, _event()) == pipeline.CORRELATED
    flow.open.assert_not_called()
    flow.investigate.assert_not_called()
    flow.conn.commit.assert_called_once()


def test_closing_event_resolves_and_starts_nothing(flow):
    assert pipeline.ingest(USER, _event(pipeline.STATE_CLOSED)) == pipeline.RESOLVED

    flow.resolve.assert_called_once()
    flow.open.assert_not_called()
    flow.investigate.assert_not_called()
    flow.notify.assert_called_once()
    # After the commit, like a resolve in Aurora.
    assert flow.resolved_actions.call_args[0][:3] == (USER, ORG, ["incident-1"])
    flow.conn.commit.assert_called_once()


def test_closing_event_with_no_open_incident(flow):
    flow.resolve.return_value = []

    assert pipeline.ingest(USER, _event(pipeline.STATE_CLOSED)) == pipeline.NOTHING_TO_RESOLVE
    flow.notify.assert_not_called()
    flow.resolved_actions.assert_not_called()


def test_an_orgs_closes_are_applied_one_at_a_time_whatever_their_source(flow):
    # Two alerts in one incident, closed at once, would each see the other open,
    # and a folded alert can come from another source.
    pipeline.ingest(USER, _event(pipeline.STATE_CLOSED))
    pipeline.ingest(USER, _event(pipeline.STATE_CLOSED, source="railway", external_id="deployment:p:e:s"))

    cursor = flow.conn.cursor.return_value.__enter__.return_value
    locks = [call.args[1][0] for call in cursor.execute.call_args_list if "pg_advisory_xact_lock" in call.args[0]]
    assert locks == [
        f"{ORG}:gcpmonitoring:inc-1", f"{ORG}:alert-closing",
        f"{ORG}:railway:deployment:p:e:s", f"{ORG}:alert-closing",
    ]


def test_an_alert_that_names_nothing_is_not_folded_into_another_incident(flow):
    flow.correlated.return_value = True

    assert pipeline.ingest(USER, _event(correlate=False)) == pipeline.OPENED
    flow.correlated.assert_not_called()


def test_resolved_actions_run_for_each_incident_and_a_failure_stops_nothing(monkeypatch):
    import sys
    import types

    ran, seeded = [], []
    executor = types.SimpleNamespace(dispatch_on_incident_actions=lambda user, incident, timing: ran.append((incident, timing)))
    system = types.SimpleNamespace(seed_system_actions=lambda org, user: seeded.append(org))
    monkeypatch.setitem(sys.modules, "services.actions.executor", executor)
    monkeypatch.setitem(sys.modules, "services.actions.system_actions", system)

    pipeline._run_resolved_actions(USER, ORG, ["a", "b"], "[test]")
    assert (ran, seeded) == ([("a", "resolved"), ("b", "resolved")], [ORG])

    # The first incident's failure does not cost the second its actions.
    executor.dispatch_on_incident_actions = MagicMock(side_effect=[RuntimeError("queue down"), None])
    pipeline._run_resolved_actions(USER, ORG, ["a", "b"], "[test]")
    assert executor.dispatch_on_incident_actions.call_count == 2


def test_info_event_is_only_stored(flow):
    assert pipeline.ingest(USER, _event(pipeline.STATE_INFO)) == pipeline.STORED

    flow.store.assert_called_once()
    for step in (flow.open, flow.resolve, flow.correlated, flow.investigate):
        step.assert_not_called()
    flow.conn.commit.assert_called_once()


def test_a_failure_after_the_delivery_is_stored_leaves_nothing_behind(flow):
    """Otherwise the task's retry would see a duplicate and the alert would be lost."""
    flow.open.side_effect = RuntimeError("database went away")
    event = _event()

    with pytest.raises(RuntimeError):
        pipeline.ingest(USER, event)

    flow.conn.commit.assert_not_called()
    flow.conn.rollback.assert_called_once()
    flow.investigate.assert_not_called()


def test_user_without_an_organization_stores_nothing(flow, monkeypatch):
    import utils.auth.stateless_auth as stateless_auth

    monkeypatch.setattr(stateless_auth, "set_rls_context", lambda *a, **k: None)

    assert pipeline.ingest(USER, _event()) == pipeline.NO_ORGANIZATION
    flow.store.assert_not_called()


def test_open_arriving_after_its_close_opens_nothing(flow):
    """Nothing would ever close that incident: its closing event has come and gone."""
    flow.closed_first.return_value = True

    assert pipeline.ingest(USER, _event()) == pipeline.ALREADY_CLOSED

    for step in (flow.open, flow.correlated, flow.investigate):
        step.assert_not_called()
    flow.conn.commit.assert_called_once()  # the delivery itself is kept


def test_retry_after_a_failed_start_starts_the_investigation(flow):
    """The incident was committed before the start failed, so the retry is a duplicate."""
    flow.investigate.side_effect = pipeline.InvestigationNotStarted("queue down")
    event = _event()
    with pytest.raises(pipeline.InvestigationNotStarted):
        pipeline.ingest(USER, event)

    flow.investigate.reset_mock(side_effect=True)
    flow.store.return_value = None
    flow.unstarted.return_value = "incident-1"

    assert pipeline.ingest(USER, _event()) == pipeline.DUPLICATE
    flow.investigate.assert_called_once()
    assert flow.investigate.call_args[0][1] == "incident-1"
    flow.open.assert_called_once()  # from the first attempt only


def test_values_postgres_refuses_are_removed_before_storing(flow):
    hostile = _event(
        title="Checkout\x00 5xx", service="check\ud800out",
        metadata={"labels": {"a\x00": float("nan")}}, payload={"note": "x\x00y", "value": float("inf")},
    )

    pipeline.ingest(USER, hostile)

    stored = flow.store.call_args[0][3]
    assert (stored.title, stored.service) == ("Checkout 5xx", "check?out")
    assert stored.metadata == {"labels": {"a": None}}
    assert stored.payload == {"note": "xy", "value": None}


def test_deeply_nested_payload_is_cut_off_not_refused():
    nested = leaf = {}
    for _ in range(200):
        leaf["child"] = {}
        leaf = leaf["child"]

    assert "[nested too deeply]" in json.dumps(pipeline.storable(nested))


def test_a_time_at_the_edge_of_the_calendar_is_treated_as_missing():
    from datetime import timedelta
    edge = datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-10)))

    assert pipeline._naive_utc(edge) is None


def test_correlation_failure_keeps_the_stored_delivery(monkeypatch):
    import services.correlation.alert_correlator as alert_correlator

    class Broken:
        def correlate(self, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(alert_correlator, "AlertCorrelator", Broken)
    cursor = MagicMock()

    assert pipeline._correlated(cursor, USER, ORG, _event(), 7, {}) is False
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    # Back to the savepoint, not a full rollback, which would drop the delivery.
    assert statements == ["SAVEPOINT alert_correlation", "ROLLBACK TO SAVEPOINT alert_correlation"]


@pytest.fixture
def start(monkeypatch):
    """_start_investigation's three collaborators, faked."""
    import chat.background.rca_dispatch as rca_dispatch
    import chat.background.rca_prompt_builder as prompt_builder
    import chat.background.summarization as summarization

    fakes = MagicMock()
    fakes.dispatch.return_value = rca_dispatch.DISPATCHED
    monkeypatch.setattr(summarization, "generate_incident_summary", fakes.summary)
    monkeypatch.setattr(prompt_builder, "build_rca_prompt", lambda *a, **k: ("prompt", "rail"))
    monkeypatch.setattr(rca_dispatch, "dispatch_alert_rca", fakes.dispatch)
    return fakes


def test_investigation_start_queues_the_rca_and_the_summary(start):
    pipeline._start_investigation(USER, "incident-1", _event(), {})

    start.dispatch.assert_called_once()
    start.summary.delay.assert_called_once()


@pytest.mark.parametrize("break_it", [
    lambda fakes: setattr(fakes.dispatch, "return_value", "failed"),
    lambda fakes: setattr(fakes.dispatch, "side_effect", RuntimeError("queue down")),
    lambda fakes: setattr(fakes.summary.delay, "side_effect", RuntimeError("broker down")),
])
def test_a_start_that_fails_is_reported_so_the_delivery_is_retried(start, break_it):
    """The incident is committed by then: a swallowed failure leaves it with no RCA."""
    break_it(start)
    event = _event()

    with pytest.raises(pipeline.InvestigationNotStarted):
        pipeline._start_investigation(USER, "incident-1", event, {})


def test_an_incident_the_dispatcher_cannot_see_is_not_retried(start):
    start.dispatch.return_value = "missing"

    pipeline._start_investigation(USER, "incident-1", _event(), {})

    start.summary.delay.assert_not_called()


# ---------------------------------------------------------------------------
# On Postgres
# ---------------------------------------------------------------------------

@pytest.fixture
def pg(db_session):
    cursor = db_session.cursor()
    cursor.execute("""
        CREATE TEMP TABLE webhook_alert_events (
            id SERIAL PRIMARY KEY, user_id VARCHAR(1000), org_id VARCHAR(255), source VARCHAR(50),
            external_id TEXT, dedupe_key TEXT, state VARCHAR(20), title TEXT, service VARCHAR(255),
            severity VARCHAR(20), payload JSONB, occurred_at TIMESTAMP, received_at TIMESTAMP,
            UNIQUE (org_id, source, dedupe_key)) ON COMMIT DROP;
        CREATE TEMP TABLE incidents (
            id SERIAL PRIMARY KEY, user_id VARCHAR(1000), org_id VARCHAR(255), source_type VARCHAR(50),
            source_alert_id INTEGER, alert_title TEXT, alert_service TEXT, severity VARCHAR(20),
            status VARCHAR(20), started_at TIMESTAMP, resolved_at TIMESTAMP, alert_metadata JSONB,
            alert_fired_at TIMESTAMP, affected_services TEXT[], updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            rca_dispatched_at TIMESTAMP, aurora_status VARCHAR(20) DEFAULT 'idle',
            UNIQUE (org_id, source_type, source_alert_id, user_id)) ON COMMIT DROP;
        CREATE TEMP TABLE incident_alerts (
            id SERIAL PRIMARY KEY, user_id VARCHAR(1000), org_id VARCHAR(255), incident_id INTEGER,
            source_type VARCHAR(50), source_alert_id INTEGER, alert_title TEXT, alert_service TEXT,
            alert_severity VARCHAR(20), correlation_strategy VARCHAR(50), correlation_score FLOAT,
            alert_metadata JSONB) ON COMMIT DROP;
        CREATE TEMP TABLE incident_lifecycle_events (
            id SERIAL PRIMARY KEY, incident_id INTEGER, user_id VARCHAR(1000), org_id VARCHAR(255),
            event_type VARCHAR(50), previous_value TEXT, new_value TEXT) ON COMMIT DROP;
    """)
    return cursor


def _open(cursor, event, org=ORG):
    event_id = pipeline._store_event(cursor, USER, org, event, T0)
    metadata = {**event.metadata, "externalId": event.external_id}
    return pipeline._open_incident(cursor, USER, org, event, event_id, metadata, T0)


def _close(cursor, event, org=ORG):
    event_id = pipeline._store_event(cursor, USER, org, event, T0)
    return pipeline._resolve_incidents(cursor, USER, org, event, event_id)


def _incident(cursor, incident_id):
    cursor.execute("SELECT status, resolved_at FROM incidents WHERE id = %s", (incident_id,))
    return cursor.fetchone()


def test_pg_a_delivery_is_stored_once(pg):
    assert pipeline._store_event(pg, USER, ORG, _event(), T0) is not None
    assert pipeline._store_event(pg, USER, ORG, _event(), T0) is None
    # The same key from another organization or platform is a different delivery.
    assert pipeline._store_event(pg, USER, "org-2", _event(), T0) is not None
    assert pipeline._store_event(pg, USER, ORG, _event(source="vercel"), T0) is not None


def test_pg_close_resolves_at_the_time_the_platform_reports(pg):
    incident_id = _open(pg, _event())
    ended = datetime(2026, 12, 15, 10, 42, tzinfo=timezone.utc)

    assert _close(pg, _event(pipeline.STATE_CLOSED, closed_at=ended)) == [incident_id]
    assert _incident(pg, incident_id) == ("resolved", ended.replace(tzinfo=None))
    pg.execute("SELECT event_type, previous_value, new_value FROM incident_lifecycle_events "
               "WHERE incident_id = %s ORDER BY id", (incident_id,))
    assert pg.fetchall() == [("created", None, "investigating"), ("resolved", "investigating", "resolved")]


def test_pg_close_without_a_time_uses_now(pg):
    incident_id = _open(pg, _event())
    _close(pg, _event(pipeline.STATE_CLOSED))
    status, resolved_at = _incident(pg, incident_id)
    assert status == "resolved"
    assert resolved_at is not None


def test_pg_close_resolves_an_analyzed_incident(pg):
    incident_id = _open(pg, _event())
    pg.execute("UPDATE incidents SET status = 'analyzed' WHERE id = %s", (incident_id,))

    assert _close(pg, _event(pipeline.STATE_CLOSED)) == [incident_id]


@pytest.mark.parametrize("status", ["resolved", "merged"])
def test_pg_close_leaves_an_incident_that_is_no_longer_open(pg, status):
    incident_id = _open(pg, _event())
    earlier = datetime(2026, 12, 15, 10, 5)
    pg.execute("UPDATE incidents SET status = %s, resolved_at = %s WHERE id = %s", (status, earlier, incident_id))

    assert _close(pg, _event(pipeline.STATE_CLOSED, closed_at=T0)) == []
    assert _incident(pg, incident_id) == (status, earlier)


def test_pg_close_touches_only_the_named_problem(pg):
    mine = _open(pg, _event())
    other_problem = _open(pg, _event(external_id="inc-2", dedupe_key="inc-2:open"))
    other_platform = _open(pg, _event(source="vercel"))
    other_org = _open(pg, _event(), org="org-2")

    assert _close(pg, _event(pipeline.STATE_CLOSED)) == [mine]
    for incident_id in (other_problem, other_platform, other_org):
        assert _incident(pg, incident_id)[0] == "investigating"


def test_pg_close_resolves_every_open_incident_for_the_same_service(pg):
    """A platform whose id names a service, not an occurrence: two failures, one recovery."""
    first = _open(pg, _event(source="vercel", external_id="deployment:p:e:s", dedupe_key="crash-1"))
    second = _open(pg, _event(source="vercel", external_id="deployment:p:e:s", dedupe_key="crash-2"))
    closing = _event(pipeline.STATE_CLOSED, source="vercel", external_id="deployment:p:e:s", dedupe_key="ok-1")

    assert sorted(_close(pg, closing)) == sorted([first, second])


def test_pg_a_late_close_leaves_the_newer_incident_open(pg):
    """A recovery at 10:00 is delivered after the failure at 10:05."""
    crash_at = datetime(2026, 12, 15, 10, 5, tzinfo=timezone.utc)
    crashed = _open(pg, _event(source="vercel", external_id="deployment:p:e:s", dedupe_key="crash", fired_at=crash_at))
    late = _event(pipeline.STATE_CLOSED, source="vercel", external_id="deployment:p:e:s", dedupe_key="ok", closed_at=T0)

    assert _close(pg, late) == []
    assert _incident(pg, crashed)[0] == "investigating"

    after = datetime(2026, 12, 15, 10, 9, tzinfo=timezone.utc)
    assert _close(pg, _event(pipeline.STATE_CLOSED, source="vercel", external_id="deployment:p:e:s",
                             dedupe_key="ok-2", closed_at=after)) == [crashed]


def test_pg_close_stored_first_is_found_by_its_open(pg):
    ended = datetime(2026, 12, 15, 10, 42, tzinfo=timezone.utc)
    _close(pg, _event(pipeline.STATE_CLOSED, closed_at=ended))

    assert pipeline._closed_before_it_opened(pg, ORG, _event()) is True
    # Another problem, another org, and a problem that began after that close.
    assert pipeline._closed_before_it_opened(pg, ORG, _event(external_id="inc-2")) is False
    assert pipeline._closed_before_it_opened(pg, "org-2", _event()) is False
    later = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    assert pipeline._closed_before_it_opened(pg, ORG, _event(fired_at=later)) is False
    assert pipeline._closed_before_it_opened(pg, ORG, _event(fired_at=None)) is False


def test_pg_a_stored_open_delivery_leads_back_to_its_incident(pg):
    incident_id = _open(pg, _event())

    assert pipeline._unstarted_incident(pg, ORG, _event()) == incident_id
    assert pipeline._unstarted_incident(pg, "org-2", _event()) is None
    pg.execute("UPDATE incidents SET status = 'analyzed' WHERE id = %s", (incident_id,))
    assert pipeline._unstarted_incident(pg, ORG, _event()) is None


@pytest.mark.parametrize("started", ["rca_dispatched_at = LOCALTIMESTAMP", "aurora_status = 'queued'"])
def test_pg_a_repeated_notification_finds_nothing_to_start_once_the_rca_was(pg, started):
    incident_id = _open(pg, _event())
    pg.execute(f"UPDATE incidents SET {started} WHERE id = %s", (incident_id,))

    assert pipeline._unstarted_incident(pg, ORG, _event()) is None


def _fold(cursor, incident_id, event):
    """What the correlator stores when it folds *event* into an open incident."""
    event_id = pipeline._store_event(cursor, USER, ORG, event, T0)
    cursor.execute(
        """INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id,
                                        correlation_strategy, alert_metadata)
           VALUES (%s, %s, %s, %s, %s, 'topology', %s)""",
        (USER, ORG, incident_id, event.source, event_id, json.dumps({"externalId": event.external_id})),
    )


def test_pg_an_incident_stays_open_while_an_alert_folded_into_it_is(pg):
    later = T0 + timedelta(minutes=10)
    incident_id = _open(pg, _event())
    _fold(pg, incident_id, _event(external_id="inc-2", dedupe_key="inc-2:open"))

    first = _event(pipeline.STATE_CLOSED, closed_at=later)
    assert _close(pg, first) == []
    assert _incident(pg, incident_id)[0] == "investigating"

    # The folded alert's own close finds the incident, and nothing else in it is open now.
    second = _event(pipeline.STATE_CLOSED, external_id="inc-2", dedupe_key="inc-2:closed", closed_at=later)
    assert _close(pg, second) == [incident_id]


def _rootly(event_type, **incident):
    from routes.rootly.tasks import parse_event

    return parse_event({
        "event": {"id": event_type, "type": event_type, "issued_at": "2026-12-15T12:00:00.000+01:00"},
        "data": {"id": "inc-1", "title": "Checkout down", "kind": "normal",
                 "started_at": "2026-12-15T11:00:00.000+01:00", **incident},
    })


def _apply(cursor, event):
    return pipeline._apply(cursor, USER, ORG, event, {**event.metadata, "externalId": event.external_id}, T0)


@pytest.mark.parametrize("resolved_at, recorded", [
    ("2026-12-15T11:42:00.000+01:00", datetime(2026, 12, 15, 10, 42)),
    # Edited to before the start: resolved all the same, at the time of the event.
    ("2026-12-15T09:00:00.000+01:00", datetime(2026, 12, 15, 11, 0)),
])
def test_pg_a_rootly_incident_opens_once_and_resolves(pg, monkeypatch, resolved_at, recorded):
    monkeypatch.setattr(pipeline, "_correlated", lambda *args: False)
    outcome, (incident_id,) = _apply(pg, _rootly("incident.created"))
    assert outcome == pipeline.OPENED
    assert _apply(pg, _rootly("incident.created"))[0] == pipeline.DUPLICATE

    assert _apply(pg, _rootly("incident.resolved", resolved_at=resolved_at)) == (pipeline.RESOLVED, [incident_id])
    assert _incident(pg, incident_id) == ("resolved", recorded)
    # Rootly closes an incident after it is resolved: nothing is left to do.
    assert _apply(pg, _rootly("incident.closed")) == (pipeline.NOTHING_TO_RESOLVE, [])


def test_pg_a_rootly_incident_whose_end_arrives_first_does_not_open(pg, monkeypatch):
    monkeypatch.setattr(pipeline, "_correlated", lambda *args: False)
    _apply(pg, _rootly("incident.cancelled"))

    assert _apply(pg, _rootly("incident.created")) == (pipeline.ALREADY_CLOSED, [])


def test_pg_hostile_text_is_stored(pg):
    event = _event(title="a\x00b", payload={"k\x00": "v\ud800", "n": float("nan")})
    cleaned = pipeline.replace(event, title=pipeline.storable(event.title), payload=pipeline.storable(event.payload))

    assert pipeline._store_event(pg, USER, ORG, cleaned, T0) is not None
