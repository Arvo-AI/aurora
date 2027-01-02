"""One pipeline for alerts that arrive by webhook from a platform's own alerting.

Google Cloud Monitoring, Vercel, Railway and Rootly each send a different payload and
then need the same thing done with it: store the delivery once, fold the alert
into an incident that is already open for the same problem or open a new one,
start the investigation, and close the incident when the platform says the
problem is over. Each platform's module turns its payload into an AlertEvent;
everything after that is here.

An incident is closed only when the platform sends something that means
"over". A platform with no such signal leaves its incidents open until someone
resolves them in Aurora: guessing would close incidents that are still
happening.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

EVENTS_TABLE = "webhook_alert_events"

# What an event means for an incident.
STATE_OPEN = "open"      # a problem started: open an incident and investigate
STATE_CLOSED = "closed"  # the problem named by external_id is over: resolve its incident
STATE_INFO = "info"      # worth keeping for an investigation to read, opens nothing

# What ingest() did with an event.
DUPLICATE = "duplicate"
STORED = "stored"
CORRELATED = "correlated"
OPENED = "opened"
RESOLVED = "resolved"
NOTHING_TO_RESOLVE = "nothing_to_resolve"
ALREADY_CLOSED = "already_closed"  # the event that closes this problem arrived first
NO_ORGANIZATION = "no_organization"

_MAX_DEPTH = 40


_OUTCOME_LOG = {
    DUPLICATE: "Delivery already stored",
    STORED: "Stored",
    CORRELATED: "Folded into an open incident",
    OPENED: "Opened an incident",
    RESOLVED: "Resolved",
    NOTHING_TO_RESOLVE: "Closing event matched no open incident",
    ALREADY_CLOSED: "The closing event arrived first; no incident opened",
}


class InvestigationNotStarted(Exception):
    """The incident is open and stored, and its investigation could not be queued.

    The calling task retries the delivery. ingest() then finds the delivery
    already stored and tries only the start again.
    """


def text(value: Any, limit: int = 500) -> str:
    """A payload field as a bounded string; "" when it is absent."""
    return str(value).strip()[:limit] if value not in (None, "") else ""


def storable(value: Any, depth: int = 0) -> Any:
    """*value* as PostgreSQL will accept it in a text or JSONB column.

    A webhook body is whatever its sender wrote. PostgreSQL refuses a NUL
    character, a surrogate with no pair and a NaN, and one refused value would
    fail the whole delivery on every retry.
    """
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth >= _MAX_DEPTH:
        return None if value is None or isinstance(value, (bool, int)) else "[nested too deeply]"
    if isinstance(value, dict):
        return {storable(str(key), depth): storable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [storable(item, depth + 1) for item in value]
    return value


@dataclass(frozen=True)
class AlertEvent:
    """A platform's alert, reduced to what the pipeline needs.

    ``external_id`` is the platform's name for the problem and is what ties an
    opening event to the event that closes it. ``dedupe_key`` names this one
    delivery, so a retried request is stored and acted on once.
    """

    source: str
    external_id: str
    dedupe_key: str
    state: str
    title: str
    service: str = "unknown"
    severity: str = "unknown"
    fired_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    payload: Dict[str, Any] = field(default_factory=dict)
    # False when nothing in the alert says what failed (a Railway deployment
    # that names no service): folding it into another incident would be a guess.
    correlate: bool = True


def _naive_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """For the TIMESTAMP columns, which hold UTC with no zone."""
    if moment is None or moment.tzinfo is None:
        return moment
    try:
        return moment.astimezone(timezone.utc).replace(tzinfo=None)
    except (OverflowError, ValueError):
        return None  # a time at the edge of the calendar; treated as not given


def _store_event(cursor, user_id: str, org_id: str, event: AlertEvent, received_at: datetime) -> Optional[int]:
    """Insert the delivery. None when this delivery was stored before."""
    cursor.execute(
        f"""INSERT INTO {EVENTS_TABLE}
            (user_id, org_id, source, external_id, dedupe_key, state, title, service, severity, payload,
             occurred_at, received_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (org_id, source, dedupe_key) DO NOTHING
            RETURNING id""",
        (user_id, org_id, event.source, event.external_id, event.dedupe_key, event.state,
         event.title, event.service[:255], event.severity, json.dumps(event.payload, default=str),
         _naive_utc(event.closed_at or event.fired_at), _naive_utc(received_at)),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _closed_before_it_opened(cursor, org_id: str, event: AlertEvent) -> bool:
    """Whether the event that closes this problem is already stored.

    Deliveries are not ordered. When "closed" arrives before "open", opening an
    incident would leave it open for good: nothing else will close it.
    """
    fired_at = _naive_utc(event.fired_at)
    if fired_at is None:
        return False
    cursor.execute(
        f"""SELECT 1 FROM {EVENTS_TABLE}
            WHERE org_id = %s AND source = %s AND external_id = %s
              AND state = %s AND occurred_at >= %s
            LIMIT 1""",
        (org_id, event.source, event.external_id, STATE_CLOSED, fired_at),
    )
    return cursor.fetchone() is not None


def _unstarted_incident(cursor, org_id: str, event: AlertEvent):
    """The incident a stored opening delivery opened, if no RCA was ever started or queued for it.

    A platform sends the same notification again for many reasons. Only a
    retry after a failed start has anything left to do.
    """
    cursor.execute(
        f"""SELECT i.id FROM incidents i
            JOIN {EVENTS_TABLE} e ON e.id = i.source_alert_id
            WHERE e.org_id = %s AND e.source = %s AND e.dedupe_key = %s
              AND i.org_id = e.org_id AND i.source_type = e.source AND i.status = 'investigating'
              AND i.rca_dispatched_at IS NULL AND COALESCE(i.aurora_status, 'idle') = 'idle'
            LIMIT 1""",
        (org_id, event.source, event.dedupe_key),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _correlated(cursor, user_id: str, org_id: str, event: AlertEvent, event_id: int,
                metadata: Dict[str, Any]) -> bool:
    """Whether the alert was folded into an incident that is already open.

    Runs inside a savepoint: a correlation failure must not lose the alert, and
    must not undo the stored delivery either. The alert then gets its own incident.
    """
    from services.correlation import apply_correlation_outcome
    from services.correlation.alert_correlator import AlertCorrelator

    cursor.execute("SAVEPOINT alert_correlation")
    try:
        result = AlertCorrelator().correlate(
            cursor=cursor, user_id=user_id, source_type=event.source,
            source_alert_id=event_id, alert_title=event.title,
            alert_service=event.service, alert_severity=event.severity,
            alert_metadata=metadata, org_id=org_id,
        )
        folded = bool(result.is_correlated and apply_correlation_outcome(
            cursor=cursor, user_id=user_id, incident_id=result.incident_id,
            source_type=event.source, source_alert_id=event_id,
            alert_title=event.title, alert_service=event.service, alert_severity=event.severity,
            correlation_result=result, alert_metadata=metadata,
            raw_payload=event.payload, org_id=org_id, hint_only_eligible=True,
        ))
        cursor.execute("RELEASE SAVEPOINT alert_correlation")
        return folded
    except Exception as exc:
        cursor.execute("ROLLBACK TO SAVEPOINT alert_correlation")
        logger.warning("[AlertIngest:%s] Correlation failed, opening an incident: %s", event.source, exc)
        return False


def _open_incident(cursor, user_id: str, org_id: str, event: AlertEvent, event_id: int,
                   metadata: Dict[str, Any], received_at: datetime):
    cursor.execute(
        """INSERT INTO incidents
           (user_id, org_id, source_type, source_alert_id, alert_title, alert_service,
            severity, status, started_at, alert_metadata, alert_fired_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, 'investigating', %s, %s, %s)
           ON CONFLICT (org_id, source_type, source_alert_id, user_id) DO UPDATE
           SET updated_at = CURRENT_TIMESTAMP,
               alert_metadata = EXCLUDED.alert_metadata,
               alert_fired_at = COALESCE(EXCLUDED.alert_fired_at, incidents.alert_fired_at)
           RETURNING id""",
        (user_id, org_id, event.source, event_id, event.title, event.service[:255], event.severity,
         _naive_utc(received_at), json.dumps(metadata, default=str), _naive_utc(event.fired_at)),
    )
    row = cursor.fetchone()
    incident_id = row[0] if row else None
    if not incident_id:
        return None
    cursor.execute(
        """INSERT INTO incident_alerts
           (user_id, org_id, incident_id, source_type, source_alert_id, alert_title,
            alert_service, alert_severity, correlation_strategy, correlation_score, alert_metadata)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'primary', 1.0, %s)""",
        (user_id, org_id, incident_id, event.source, event_id, event.title,
         event.service[:255], event.severity, json.dumps(metadata, default=str)),
    )
    cursor.execute("UPDATE incidents SET affected_services = ARRAY[%s] WHERE id = %s",
                   (event.service[:255], incident_id))
    cursor.execute(
        """INSERT INTO incident_lifecycle_events
           (incident_id, user_id, org_id, event_type, previous_value, new_value)
           VALUES (%s, %s, %s, 'created', NULL, 'investigating')""",
        (incident_id, user_id, org_id),
    )
    return incident_id


def _resolve_incidents(cursor, user_id: str, org_id: str, event: AlertEvent, event_id: int) -> list:
    """Resolve every open incident that holds the problem ``external_id`` and no other open one.

    Only incidents that are still open: one a person already resolved keeps
    their time, and a merged one is its parent's to close. Usually there is one;
    a platform whose id names a service, not an occurrence, can have several.

    An incident holds every alert that was folded into it. While another of
    its alerts from these platforms has no closing event, the incident stays
    open; the event that closes the last of them resolves it.

    Only incidents that began no later than the closing event's own time. A
    late delivery ("deployed" at 10:00, arriving after a crash at 10:05) must
    not close the newer problem.
    """
    closed_at = _naive_utc(event.closed_at)
    cursor.execute(
        f"""WITH target AS (
               SELECT i.id, i.status FROM incidents i
               WHERE i.org_id = %(org)s
                 AND i.status IN ('investigating', 'analyzed')
                 AND (%(closed_at)s::timestamp IS NULL
                      OR COALESCE(i.alert_fired_at, i.started_at) <= %(closed_at)s::timestamp)
                 AND ((i.source_type = %(source)s AND i.alert_metadata->>'externalId' = %(external_id)s)
                      OR EXISTS (
                          SELECT 1 FROM incident_alerts held
                          WHERE held.incident_id = i.id AND held.org_id = i.org_id
                            AND held.source_type = %(source)s
                            AND held.alert_metadata->>'externalId' = %(external_id)s
                            AND held.correlation_strategy <> 'resolved_webhook'))
                 AND NOT EXISTS (
                     SELECT 1 FROM incident_alerts other
                     JOIN {EVENTS_TABLE} opened
                       ON opened.id = other.source_alert_id AND opened.source = other.source_type
                      AND opened.org_id = other.org_id
                     WHERE other.incident_id = i.id AND other.org_id = i.org_id
                       AND opened.state = %(open)s
                       AND (opened.source, opened.external_id) <> (%(source)s, %(external_id)s)
                       AND NOT EXISTS (
                           SELECT 1 FROM {EVENTS_TABLE} ended
                           WHERE ended.org_id = opened.org_id AND ended.source = opened.source
                             AND ended.external_id = opened.external_id AND ended.state = %(closed)s
                             AND (opened.occurred_at IS NULL OR ended.occurred_at >= opened.occurred_at)))
               FOR UPDATE OF i
           )
           UPDATE incidents
           SET status = 'resolved',
               resolved_at = COALESCE(%(closed_at)s, CURRENT_TIMESTAMP),
               updated_at = CURRENT_TIMESTAMP
           FROM target
           WHERE incidents.id = target.id
           RETURNING incidents.id, target.status""",
        {"org": org_id, "source": event.source, "external_id": event.external_id,
         "closed_at": closed_at, "open": STATE_OPEN, "closed": STATE_CLOSED},
    )
    resolved = cursor.fetchall()
    for incident_id, previous_status in resolved:
        cursor.execute(
            """INSERT INTO incident_alerts
               (user_id, org_id, incident_id, source_type, source_alert_id, alert_title,
                alert_service, alert_severity, correlation_strategy, correlation_score, alert_metadata)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'resolved_webhook', 1.0, %s)""",
            (user_id, org_id, incident_id, event.source, event_id, event.title, event.service[:255],
             event.severity, json.dumps({"resolved_webhook": True, "externalId": event.external_id})),
        )
        cursor.execute(
            """INSERT INTO incident_lifecycle_events
               (incident_id, user_id, org_id, event_type, previous_value, new_value)
               VALUES (%s, %s, %s, 'resolved', %s, 'resolved')""",
            (incident_id, user_id, org_id, previous_status),
        )
    return [incident_id for incident_id, _ in resolved]


def _notify(user_id: str, org_id: str, incident_id: Any, source: str) -> None:
    try:
        from routes.incidents_sse import broadcast_incident_update_to_user_connections

        broadcast_incident_update_to_user_connections(
            user_id, {"type": "incident_update", "incident_id": str(incident_id), "source": source},
            org_id=org_id,
        )
    except Exception as exc:
        logger.debug("[AlertIngest:%s] Could not notify open pages: %s", source, exc)


def _run_resolved_actions(user_id: str, org_id: str, incident_ids: list, prefix: str) -> None:
    """Run the org's "on incident resolved" actions, as resolving in Aurora does.

    Only for incidents this delivery resolved, so a repeated close runs nothing.
    A failure is logged and goes no further: the incident is resolved either
    way, and one incident's failure must not cost the next its actions.
    """
    try:
        from services.actions.executor import dispatch_on_incident_actions
        from services.actions.system_actions import seed_system_actions

        seed_system_actions(org_id, user_id)
    except Exception:
        logger.warning("%s on-resolved actions could not be prepared", prefix, exc_info=True)
        return
    for incident_id in incident_ids:
        try:
            dispatch_on_incident_actions(user_id, str(incident_id), timing="resolved")
        except Exception:
            logger.warning("%s on-resolved actions failed for an incident", prefix, exc_info=True)


def _start_investigation(user_id: str, incident_id: Any, event: AlertEvent, metadata: Dict[str, Any]) -> None:
    """Queue the incident's summary and its RCA. Safe to call again for the same incident.

    Raises InvestigationNotStarted when a temporary failure stopped it: the
    incident is committed by now, so nothing else would start its RCA.
    """
    from chat.background.rca_dispatch import FAILED, MISSING, dispatch_alert_rca
    from chat.background.rca_prompt_builder import build_rca_prompt
    from chat.background.summarization import generate_incident_summary

    prefix = f"[AlertIngest:{event.source}]"
    try:
        prompt, rail_text = build_rca_prompt(event.source, event.title, event.payload, user_id=user_id)
        outcome = dispatch_alert_rca(
            user_id=user_id, incident_id=incident_id, source=event.source,
            prompt=prompt, rail_text=rail_text,
            trigger_metadata={"source": event.source, "external_id": event.external_id},
            session_title=f"RCA: {event.title}",
            log_prefix=prefix,
        )
        if outcome == FAILED:
            raise InvestigationNotStarted(f"RCA dispatch failed for incident {incident_id}")
        if outcome == MISSING:
            logger.error("%s Incident %s was not visible to the RCA dispatcher", prefix, incident_id)
            return
        generate_incident_summary.delay(
            incident_id=str(incident_id), user_id=user_id, source_type=event.source,
            alert_title=event.title, severity=event.severity, service=event.service,
            raw_payload=event.payload, alert_metadata=metadata,
        )
    except InvestigationNotStarted:
        raise
    except Exception as exc:
        raise InvestigationNotStarted(f"could not start the investigation of incident {incident_id}") from exc


def _apply(cursor, user_id: str, org_id: str, event: AlertEvent, metadata: Dict[str, Any],
           received_at: datetime) -> Tuple[str, list]:
    """Store the delivery and change incidents for it. (outcome, incident ids touched).

    For a delivery stored before, the one id is the incident it opened if that
    incident may still need its investigation started.
    """
    # One problem's events are applied one at a time: an "open" and its "closed"
    # handled by two workers at once would each miss what the other is writing.
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                   (f"{org_id}:{event.source}:{event.external_id}",))
    event_id = _store_event(cursor, user_id, org_id, event, received_at)
    if event_id is None:
        unstarted = _unstarted_incident(cursor, org_id, event) if event.state == STATE_OPEN else None
        return DUPLICATE, [unstarted] if unstarted else []
    if event.state == STATE_CLOSED:
        # An incident can hold alerts with different external ids, from any
        # source. Two closes applied at once would each still see the other's
        # alert as open and leave the incident open for good, so an org's
        # closes run one at a time; the statement below then sees every close
        # committed before it.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       (f"{org_id}:alert-closing",))
        resolved = _resolve_incidents(cursor, user_id, org_id, event, event_id)
        return (RESOLVED if resolved else NOTHING_TO_RESOLVE), resolved
    if event.state != STATE_OPEN:
        return STORED, []
    if _closed_before_it_opened(cursor, org_id, event):
        return ALREADY_CLOSED, []
    if event.correlate and _correlated(cursor, user_id, org_id, event, event_id, metadata):
        return CORRELATED, []
    incident_id = _open_incident(cursor, user_id, org_id, event, event_id, metadata, received_at)
    return (OPENED, [incident_id]) if incident_id else (STORED, [])


def ingest(user_id: str, event: AlertEvent, received_at: Optional[datetime] = None) -> str:
    """Store one event and act on it. Returns what was done.

    Raises on a database failure, and when an opened incident's investigation
    could not be queued, so the calling task can retry the delivery; the unique
    delivery key makes a retry safe.
    """
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    received_at = received_at or datetime.now(timezone.utc)
    prefix = f"[AlertIngest:{event.source}]"
    event = replace(
        event, external_id=storable(event.external_id), dedupe_key=storable(event.dedupe_key),
        title=storable(event.title), service=storable(event.service),
        metadata=storable(event.metadata), payload=storable(event.payload),
    )
    # externalId is how a later closing event finds the incident it closes.
    metadata = {**event.metadata, "externalId": event.external_id}

    # One transaction: the delivery and what it did to an incident are stored
    # together or not at all. Storing the delivery first would make a retry
    # after a failure look like a duplicate, and the alert would be lost.
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        org_id = set_rls_context(cursor, conn, user_id, log_prefix=prefix)
        if not org_id:
            logger.warning("%s No organization for the connection's user; event dropped", prefix)
            return NO_ORGANIZATION
        try:
            outcome, touched = _apply(cursor, user_id, org_id, event, metadata, received_at)
            if outcome == DUPLICATE:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            conn.rollback()
            raise

    logger.info("%s %s%s", prefix, _OUTCOME_LOG[outcome], f" ({len(touched)} incident(s))" if touched else "")
    if outcome == DUPLICATE:
        # A retry after the start failed, or the platform sending the delivery
        # again. The dispatcher starts nothing for an RCA that is under way.
        for incident_id in touched:
            _start_investigation(user_id, incident_id, event, metadata)
        return outcome
    for incident_id in touched:
        _notify(user_id, org_id, incident_id, event.source)
    if outcome == RESOLVED:
        _run_resolved_actions(user_id, org_id, touched, prefix)
    if outcome == OPENED:
        _start_investigation(user_id, touched[0], event, metadata)
    return outcome
