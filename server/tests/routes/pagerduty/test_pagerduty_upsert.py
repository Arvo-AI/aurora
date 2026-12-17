"""The incident row a PagerDuty event writes.

Every PagerDuty event about an incident went through one upsert that wrote
the event's status over the incident's. Two things followed:

- a resolve set status 'resolved' and never `resolved_at`, so the incident
  page could not say when it was resolved and it never counted towards MTTR;
- an acknowledge wrote 'investigating' over 'analyzed', putting a finished
  investigation back to "in progress".

The status rules live in SQL, so the tests that pin them run the statement on
Postgres (against a temporary `incidents` table, so any reachable server will
do) and skip without one. The rest run everywhere.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from routes.pagerduty import tasks

T0 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def _upsert(cursor, status="investigating", at=T0, **overrides):
    args = {
        "user_id": "user-1",
        "org_id": "org-1",
        "incident_number": 4711,
        "title": "Checkout latency",
        "service": "checkout",
        "severity": "high",
        "event_status": status,
        "event_at": at,
        "received_at": at,
        "alert_metadata": {"incidentId": "PABC123"},
        "alert_fired_at": None,
    }
    args.update(overrides)
    return tasks._upsert_incident(cursor, **args)


# ---------------------------------------------------------------------------
# Without a database
# ---------------------------------------------------------------------------

def test_the_upsert_reports_what_the_row_now_holds():
    cursor = MagicMock()
    cursor.fetchone.return_value = ("incident-uuid", False, "analyzed", "analyzed")

    upserted = _upsert(cursor)

    assert upserted == tasks.UpsertedIncident("incident-uuid", False, "analyzed", "analyzed")
    params = cursor.execute.call_args[0][1]
    assert params["event_at"] == T0


def test_no_returned_row_is_not_an_incident():
    cursor = MagicMock()
    cursor.fetchone.return_value = None

    assert _upsert(cursor) == tasks.UpsertedIncident(None, False, None, None)


def test_the_event_time_is_pagerdutys_when_it_gives_one():
    received = T0 + timedelta(minutes=5)

    assert tasks._event_time({"occurred_at": "2026-12-15T10:00:00Z"}, received) == T0
    assert tasks._event_time({"occurred_at": "2026-12-15T11:00:00+01:00"}, received) == T0
    assert tasks._event_time({"occurred_at": "2026-12-15T10:00:00"}, received) == T0


@pytest.mark.parametrize("event_data", [{}, {"occurred_at": None}, {"occurred_at": ""},
                                        {"occurred_at": "yesterday"}, {"occurred_at": 1765792800}])
def test_the_event_time_falls_back_to_when_aurora_received_it(event_data):
    received = T0 + timedelta(minutes=5)

    assert tasks._event_time(event_data, received) == received


def test_no_incident_yet_precedes_nothing():
    cursor = MagicMock()
    cursor.fetchone.return_value = None

    assert tasks._existing_incident(cursor, "user-1", 4711, T0) == ({}, False)


@pytest.mark.parametrize("stored", ['{"customFields": {"runbook": "x"}}', {"customFields": {"runbook": "x"}}])
def test_the_metadata_already_held_is_read_back(stored):
    cursor = MagicMock()
    cursor.fetchone.return_value = (stored, False)

    assert tasks._existing_incident(cursor, "user-1", 4711, T0) == ({"customFields": {"runbook": "x"}}, False)


# ---------------------------------------------------------------------------
# On Postgres
# ---------------------------------------------------------------------------

@pytest.fixture
def cursor(db_session):
    """A cursor whose `incidents` is a temporary table with the columns the
    upsert touches. It shadows the real table for this connection only."""
    with db_session.cursor() as cur:
        cur.execute("SET TIME ZONE 'UTC'")
        cur.execute(
            """
            CREATE TEMP TABLE incidents (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                user_id VARCHAR(255), org_id VARCHAR(255),
                source_type VARCHAR(50), source_alert_id INTEGER,
                alert_title TEXT, alert_service TEXT, severity VARCHAR(20),
                status VARCHAR(20) NOT NULL DEFAULT 'investigating',
                started_at TIMESTAMP, alert_metadata JSONB, alert_fired_at TIMESTAMP,
                resolved_at TIMESTAMP, last_open_event_at TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (org_id, source_type, source_alert_id, user_id)
            ) ON COMMIT DROP
            """
        )
        yield cur


def _row(cursor):
    cursor.execute("SELECT status, resolved_at, started_at FROM incidents")
    rows = cursor.fetchall()
    assert len(rows) == 1
    return rows[0]


def _set_status(cursor, status):
    cursor.execute("UPDATE incidents SET status = %s", (status,))


def test_a_trigger_creates_an_open_incident(cursor):
    upserted = _upsert(cursor)

    assert upserted.inserted is True
    assert upserted.previous_status is None
    assert upserted.status == "investigating"
    assert _row(cursor) == ("investigating", None, T0.replace(tzinfo=None))


def test_resolve_sets_resolved_at(cursor):
    _upsert(cursor)
    resolved = T0 + timedelta(minutes=42)

    upserted = _upsert(cursor, status="resolved", at=resolved)

    assert upserted.inserted is False
    assert (upserted.previous_status, upserted.status) == ("investigating", "resolved")
    status, resolved_at, started_at = _row(cursor)
    assert status == "resolved"
    assert resolved_at == resolved.replace(tzinfo=None)
    assert started_at == T0.replace(tzinfo=None)


def test_a_repeated_resolve_keeps_the_first_time(cursor):
    _upsert(cursor)
    first = T0 + timedelta(minutes=42)
    _upsert(cursor, status="resolved", at=first)

    _upsert(cursor, status="resolved", at=first + timedelta(hours=1))

    assert _row(cursor)[1] == first.replace(tzinfo=None)


def test_a_resolve_resolves_an_analyzed_incident(cursor):
    _upsert(cursor)
    _set_status(cursor, "analyzed")

    upserted = _upsert(cursor, status="resolved", at=T0 + timedelta(hours=1))

    assert (upserted.previous_status, upserted.status) == ("analyzed", "resolved")
    assert _row(cursor)[1] is not None


@pytest.mark.parametrize("held", ["analyzed", "merged"])
def test_acknowledge_keeps_analyzed(cursor, held):
    _upsert(cursor)
    _set_status(cursor, held)

    upserted = _upsert(cursor, at=T0 + timedelta(minutes=3))

    assert (upserted.previous_status, upserted.status) == (held, held)
    assert _row(cursor)[:2] == (held, None)


def _resolved_incident(cursor):
    _upsert(cursor)
    resolved = T0 + timedelta(minutes=42)
    _upsert(cursor, status="resolved", at=resolved)
    return resolved


@pytest.mark.parametrize("before", [timedelta(0), timedelta(minutes=5), timedelta(minutes=42)])
def test_an_event_from_before_the_resolve_leaves_the_incident_resolved(cursor, before):
    # A late acknowledge, or a second copy of the trigger.
    resolved = _resolved_incident(cursor)

    upserted = _upsert(cursor, at=resolved - before)

    assert (upserted.previous_status, upserted.status) == ("resolved", "resolved")
    assert _row(cursor) == ("resolved", resolved.replace(tzinfo=None), T0.replace(tzinfo=None))


def test_the_task_is_told_which_events_are_from_before_the_resolve(cursor):
    # The task stops on these before correlating or starting an investigation.
    resolved = _resolved_incident(cursor)

    def precedes(at):
        return tasks._existing_incident(cursor, "user-1", 4711, at)

    assert precedes(T0) == ({"incidentId": "PABC123"}, True)
    assert precedes(resolved)[1] is True
    assert precedes(resolved + timedelta(seconds=1))[1] is False
    _upsert(cursor, at=resolved + timedelta(hours=1))
    assert precedes(T0)[1] is False  # open again: nothing to precede


def test_an_event_after_the_resolve_reopens_the_incident(cursor):
    # incident.reopened, the acknowledge that follows it, or a new trigger.
    resolved = _resolved_incident(cursor)
    reopened = resolved + timedelta(hours=2)

    upserted = _upsert(cursor, at=reopened)

    assert (upserted.previous_status, upserted.status) == ("resolved", "investigating")
    assert _row(cursor) == ("investigating", None, reopened.replace(tzinfo=None))


def test_a_reopened_incident_resolved_again_has_the_second_time(cursor):
    resolved = _resolved_incident(cursor)
    _upsert(cursor, at=resolved + timedelta(hours=2))
    second = resolved + timedelta(hours=3)

    _upsert(cursor, status="resolved", at=second)

    assert _row(cursor)[:2] == ("resolved", second.replace(tzinfo=None))


def test_an_earlier_resolve_delivered_again_leaves_a_reopened_incident_open(cursor):
    resolved = _resolved_incident(cursor)
    _upsert(cursor, at=resolved + timedelta(hours=2))

    upserted = _upsert(cursor, status="resolved", at=resolved)

    assert (upserted.previous_status, upserted.status) == ("investigating", "investigating")
    assert _row(cursor)[:2] == ("investigating", None)


def test_a_resolve_that_arrives_before_the_reopen_it_precedes_is_ignored_after_it(cursor):
    # Out of order: the acknowledge at T+10 is processed before the resolve at T+5.
    _upsert(cursor)
    _upsert(cursor, at=T0 + timedelta(minutes=10))

    assert _upsert(cursor, status="resolved", at=T0 + timedelta(minutes=5)).status == "investigating"
    assert _upsert(cursor, status="resolved", at=T0 + timedelta(minutes=11)).status == "resolved"


def test_a_late_open_event_does_not_move_the_open_time_back(cursor):
    _upsert(cursor, at=T0 + timedelta(minutes=10))
    _upsert(cursor, at=T0)

    assert _upsert(cursor, status="resolved", at=T0 + timedelta(minutes=5)).status == "investigating"


def test_an_incident_with_no_open_time_resolves(cursor):
    # Created before the column existed.
    _upsert(cursor)
    cursor.execute("UPDATE incidents SET last_open_event_at = NULL")

    assert _upsert(cursor, status="resolved", at=T0 - timedelta(minutes=1)).status == "resolved"


def test_an_incident_resolved_with_no_recorded_time_reopens(cursor):
    # Resolved before resolved_at was written: nothing to compare with.
    _resolved_incident(cursor)
    cursor.execute("UPDATE incidents SET resolved_at = NULL")

    assert _upsert(cursor, at=T0 + timedelta(minutes=1)).status == "investigating"


def test_the_comparison_holds_in_a_session_that_is_not_utc(cursor):
    cursor.execute("SET TIME ZONE 'America/Toronto'")
    resolved = _resolved_incident(cursor)

    assert _upsert(cursor, at=resolved - timedelta(minutes=1)).status == "resolved"
    assert _upsert(cursor, at=resolved + timedelta(minutes=1)).status == "investigating"


def test_a_resolve_after_a_reopen_elsewhere_takes_its_own_time(cursor):
    # Reopened through the incident API, which changes the status and leaves the time.
    _upsert(cursor)
    _upsert(cursor, status="resolved", at=T0 + timedelta(minutes=42))
    _set_status(cursor, "investigating")
    second = T0 + timedelta(hours=5)

    _upsert(cursor, status="resolved", at=second)

    assert _row(cursor)[:2] == ("resolved", second.replace(tzinfo=None))


def test_a_repeated_trigger_does_not_restart_an_open_incident(cursor):
    _upsert(cursor)
    _set_status(cursor, "analyzed")

    upserted = _upsert(cursor, at=T0 + timedelta(minutes=1))

    assert upserted.status == "analyzed"
    assert _row(cursor) == ("analyzed", None, T0.replace(tzinfo=None))


def test_an_incident_that_arrives_already_resolved_has_its_time(cursor):
    upserted = _upsert(cursor, status="resolved")

    assert upserted.inserted is True
    assert _row(cursor)[:2] == ("resolved", T0.replace(tzinfo=None))
