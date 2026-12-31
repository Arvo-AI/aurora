"""Celery tasks for PagerDuty V3 webhook processing."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, NamedTuple, Optional

from celery_config import celery_app
from chat.background.rca_prompt_builder import build_rca_prompt
from services.correlation.alert_correlator import AlertCorrelator
from services.correlation import apply_correlation_outcome
from utils.auth.stateless_auth import set_rls_context

logger = logging.getLogger(__name__)

# Delay (in seconds) to wait for runbook custom field before starting RCA
RUNBOOK_WAIT_DELAY = 5


def _extract_severity(incident: Dict[str, Any]) -> str:
    priority = incident.get("priority", {})
    if priority:
        priority_name = priority.get("name", "").lower()
        if (
            "p1" in priority_name
            or "critical" in priority_name
            or "sev1" in priority_name
        ):
            return "critical"
        elif (
            "p2" in priority_name or "high" in priority_name or "sev2" in priority_name
        ):
            return "high"
        elif (
            "p3" in priority_name
            or "medium" in priority_name
            or "sev3" in priority_name
        ):
            return "medium"
        elif "p4" in priority_name or "low" in priority_name or "sev4" in priority_name:
            return "low"

    urgency = incident.get("urgency", "").lower()
    return "high" if urgency == "high" else "medium"


def _extract_service_name(incident: Dict[str, Any]) -> str:
    service = incident.get("service", {})
    if isinstance(service, dict):
        return service.get("summary") or service.get("name") or "unknown"
    return str(service)[:255] if service else "unknown"


def _normalize_incident_status(pagerduty_status: str) -> str:
    return "resolved" if pagerduty_status.lower() == "resolved" else "investigating"


_TRIGGERED = "incident.triggered"

# Whether an event that is not a resolve happened before the incident was
# resolved. PagerDuty repeats events and delivers them late, so the event's
# own time is what tells a reopen (a trigger, a reopen or the acknowledge
# that follows one, all later than the resolve) from a late or repeated copy
# of an earlier event, which must change nothing. An incident resolved before
# resolved_at was recorded has no time to compare with and reopens, as it
# always did. resolved_at holds the session's local time, like every
# timestamp on the row.
_PRECEDES_RESOLVE_SQL = (
    "(incidents.status = 'resolved' AND incidents.resolved_at IS NOT NULL"
    " AND %(event_at)s::timestamptz <= incidents.resolved_at::timestamptz)"
)

# The other direction: whether a resolve happened before the latest event that
# said the incident was open. A reopen clears resolved_at, so without a time
# of its own on the row a second copy of the earlier resolve would close the
# incident again. last_open_event_at is NULL on incidents from before the
# column existed, and those resolve as they always did.
_STALE_RESOLVE_SQL = (
    "(incidents.status <> 'resolved' AND incidents.last_open_event_at IS NOT NULL"
    " AND %(event_at)s::timestamptz < incidents.last_open_event_at::timestamptz)"
)


class UpsertedIncident(NamedTuple):
    incident_id: Optional[Any]
    inserted: bool
    previous_status: Optional[str]
    status: Optional[str]


def _event_time(event_data: Dict[str, Any], fallback: datetime) -> datetime:
    """When PagerDuty says the event happened, else when Aurora received it."""
    occurred_at = event_data.get("occurred_at")
    if isinstance(occurred_at, str) and occurred_at:
        try:
            parsed = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            logger.debug("[PAGERDUTY] Could not parse occurred_at=%r", occurred_at)
    return fallback


_UPSERT_INCIDENT_SQL = f"""
    WITH prev AS (
        SELECT status FROM incidents
        WHERE org_id = %(org_id)s AND source_type = 'pagerduty'
          AND source_alert_id = %(incident_number)s AND user_id = %(user_id)s
    )
    INSERT INTO incidents
    (user_id, org_id, source_type, source_alert_id, alert_title, alert_service,
     severity, status, started_at, alert_metadata, alert_fired_at, resolved_at,
     last_open_event_at)
    VALUES (%(user_id)s, %(org_id)s, 'pagerduty', %(incident_number)s, %(title)s, %(service)s,
            %(severity)s, %(event_status)s, %(received_at)s, %(alert_metadata)s, %(alert_fired_at)s,
            CASE WHEN %(event_status)s = 'resolved' THEN %(event_at)s::timestamptz END,
            CASE WHEN %(event_status)s <> 'resolved' THEN %(event_at)s::timestamptz END)
    ON CONFLICT (org_id, source_type, source_alert_id, user_id) DO UPDATE
    SET updated_at = CURRENT_TIMESTAMP,
        status = CASE
            WHEN EXCLUDED.status = 'resolved' AND NOT {_STALE_RESOLVE_SQL} THEN 'resolved'
            WHEN incidents.status = 'resolved' AND NOT {_PRECEDES_RESOLVE_SQL} THEN 'investigating'
            ELSE incidents.status
        END,
        resolved_at = CASE
            -- A repeated resolve keeps the first time. A resolve of an incident
            -- that is open takes this event's, whatever an earlier cycle left.
            WHEN EXCLUDED.status = 'resolved' AND incidents.status = 'resolved'
            THEN COALESCE(incidents.resolved_at, EXCLUDED.resolved_at)
            WHEN EXCLUDED.status = 'resolved' AND NOT {_STALE_RESOLVE_SQL} THEN EXCLUDED.resolved_at
            WHEN incidents.status = 'resolved' AND NOT {_PRECEDES_RESOLVE_SQL} THEN NULL
            ELSE incidents.resolved_at
        END,
        -- GREATEST skips NULL: a resolve leaves the time as it is.
        last_open_event_at = GREATEST(incidents.last_open_event_at, EXCLUDED.last_open_event_at),
        severity = EXCLUDED.severity,
        started_at = CASE
            WHEN incidents.status = 'resolved' AND EXCLUDED.status != 'resolved' AND NOT {_PRECEDES_RESOLVE_SQL}
            THEN EXCLUDED.started_at
            ELSE incidents.started_at
        END,
        alert_metadata = EXCLUDED.alert_metadata,
        alert_fired_at = COALESCE(EXCLUDED.alert_fired_at, incidents.alert_fired_at)
    RETURNING id, (xmax = 0) AS inserted, (SELECT status FROM prev) AS previous_status, status
"""


def _existing_incident(cursor, user_id: str, incident_number: Any, event_at: datetime):
    """The metadata the incident already holds (its custom fields outlive the
    event that rewrites the row), and whether ``event_at`` is from before the
    incident was resolved. ``({}, False)`` when there is no incident yet."""
    cursor.execute(
        f"""
        SELECT alert_metadata, {_PRECEDES_RESOLVE_SQL} FROM incidents
        WHERE user_id = %(user_id)s AND source_type = 'pagerduty'
          AND source_alert_id = %(incident_number)s
        """,
        {"user_id": user_id, "incident_number": incident_number, "event_at": event_at},
    )
    row = cursor.fetchone()
    if not row:
        return {}, False
    metadata = row[0]
    if not isinstance(metadata, dict):
        try:
            metadata = json.loads(metadata) if metadata else {}
        except (json.JSONDecodeError, TypeError):
            metadata = {}
    return metadata or {}, bool(row[1])


def _upsert_incident(
    cursor,
    *,
    user_id: str,
    org_id: str,
    incident_number: Any,
    title: str,
    service: str,
    severity: str,
    event_status: str,
    event_at: datetime,
    received_at: datetime,
    alert_metadata: Dict[str, Any],
    alert_fired_at: Optional[datetime],
) -> UpsertedIncident:
    """Create the incident for a PagerDuty event, or bring the existing one up to date.

    ``event_status`` is what the event says: 'resolved' or 'investigating'. On
    an existing incident only two things change the status:

    - a resolve sets 'resolved' and stamps ``resolved_at`` with the event's
      time, once (a repeated resolve keeps the first time);
    - an event that is not a resolve and happened after the incident was
      resolved (a trigger, a reopen, the acknowledge after one) sets
      'investigating', clears ``resolved_at`` and restarts ``started_at``.
      One from before the resolve, delivered late or twice, changes nothing;
    - a resolve from before the latest event that said the incident was open
      (``last_open_event_at``) changes nothing either, so a second copy of an
      earlier resolve does not close a reopened incident.

    Anything else keeps the status the incident has. An acknowledge used to
    write 'investigating' over 'analyzed', which put a finished investigation
    back to "in progress" in the list.

    The caller owns the RLS context and the commit.
    """
    cursor.execute(
        _UPSERT_INCIDENT_SQL,
        {
            "user_id": user_id,
            "org_id": org_id,
            "incident_number": incident_number,
            "title": title,
            "service": service,
            "severity": severity,
            "event_status": event_status,
            "event_at": event_at,
            "received_at": received_at,
            "alert_metadata": json.dumps(alert_metadata),
            "alert_fired_at": alert_fired_at,
        },
    )
    row = cursor.fetchone()
    if not row:
        return UpsertedIncident(None, False, None, None)
    return UpsertedIncident(row[0], bool(row[1]), row[2], row[3])


def _should_trigger_background_chat(user_id: str, event_type: str) -> bool:
    """Check if automated RCA should be triggered for this event.

    Automated RCA is ENABLED BY DEFAULT. Users must explicitly deactivate it.
    """
    # from utils.auth.stateless_auth import get_user_preference
    # return (get_user_preference(user_id, "automated_rca_enabled", default=True) and
    #         event_type == "incident.triggered")
    return event_type == _TRIGGERED


def _retrieve_incident_number(user_id: str, incident_id: str) -> Optional[int]:
    """Retrieve incident number from PagerDuty API (fallback for V3 events missing number)."""
    from utils.auth.token_management import get_token_data
    from routes.pagerduty.pagerduty_routes import PagerDutyClient, PagerDutyAPIError

    token_data = get_token_data(user_id, "pagerduty")
    if not token_data:
        raise RuntimeError("user not connected to PagerDuty")

    client_kwargs = (
        {"oauth_token": token_data.get("access_token")}
        if token_data.get("auth_type") == "oauth"
        else {"api_token": token_data.get("api_token")}
    )
    client = PagerDutyClient(**client_kwargs)

    try:
        resp = client._request("GET", f"/incidents/{incident_id}").json()
        inc = resp.get("incident", {})
        return inc.get("number")
    except PagerDutyAPIError as e:
        raise RuntimeError(str(e))


def _process_custom_field_update(
    user_id: str,
    event_data: Dict[str, Any],
    raw_payload: Dict[str, Any],
    received_at: datetime,
) -> None:
    """Process custom field update event and merge into existing incident.

    V3 custom field events have structure:
    {
        "data": {
            "incident": {"id": "Q0I0...", "type": "incident_reference", ...},
            "custom_fields": [{"id": "P6WTW3X", "name": "runbook_link", "value": "https://...", ...}],
            "type": "incident_field_values"
        }
    }
    """
    from utils.db.connection_pool import db_pool

    data = event_data.get("data", {})
    incident_ref = data.get("incident", {})
    incident_id = incident_ref.get("id")
    custom_fields = data.get("custom_fields", [])

    if not incident_id or not custom_fields:
        return

    # Extract custom fields into a dict
    custom_field_data = {}
    for field in custom_fields:
        field_name = field.get("name")
        field_value = field.get("value")
        if field_name and field_value:
            custom_field_data[field_name] = field_value

    if not custom_field_data:
        return

    # Store the custom field event in pagerduty_events table
    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[PAGERDUTY]")
            if not org_id:
                return
            conn.commit()

            cursor.execute(
                """
                INSERT INTO pagerduty_events 
                (user_id, org_id, event_type, incident_id, incident_title, incident_status, 
                 incident_urgency, service_name, service_id, payload, received_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    org_id,
                    "incident.custom_field_values.updated",
                    incident_id,
                    None,  # No title in custom field event
                    None,  # No status
                    None,  # No urgency
                    None,  # No service
                    None,
                    json.dumps(raw_payload),
                    received_at,
                ),
            )
            conn.commit()

            # Find the incident in our DB by incident_id (from the most recent event)
            cursor.execute(
                """
                SELECT id, alert_metadata 
                FROM incidents 
                WHERE user_id = %s 
                  AND source_type = 'pagerduty'
                  AND alert_metadata->>'incidentId' = %s
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (user_id, incident_id),
            )

            result = cursor.fetchone()
            if not result:
                logger.info(
                    "[PAGERDUTY] No matching incident found for custom field update: %s",
                    incident_id,
                )
                return

            incident_db_id, existing_metadata = result
            existing_metadata = existing_metadata or {}

            # Merge custom fields into metadata
            if "customFields" not in existing_metadata:
                existing_metadata["customFields"] = {}
            existing_metadata["customFields"].update(custom_field_data)

            # Update the incident with merged metadata
            cursor.execute(
                """
                UPDATE incidents
                SET alert_metadata = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (json.dumps(existing_metadata), incident_db_id),
            )
            conn.commit()

            # Log runbook updates for debugging
            if "runbook_link" in custom_field_data:
                logger.info(
                    "[PAGERDUTY][RUNBOOK] Runbook URL updated for incident %s, delayed RCA task will pick it up if not yet executed",
                    incident_id,
                )

            # Broadcast update to frontend
            try:
                from routes.incidents_sse import (
                    broadcast_incident_update_to_user_connections,
                )

                broadcast_incident_update_to_user_connections(
                    user_id,
                    {
                        "type": "incident_update",
                        "incident_id": str(incident_db_id),
                        "source": "pagerduty",
                        "custom_fields_updated": True,
                    },
                    org_id=org_id,
                )
            except Exception as e:
                logger.warning(
                    "[PAGERDUTY] Failed to broadcast custom field update: %s", e
                )


@celery_app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=10,
    name="pagerduty.trigger_delayed_rca",
)
def trigger_delayed_rca(
    self,
    incident_db_id: str,
    user_id: str,
    incident_id: str,
    incident_title: str,
    incident_number: int,
    incident_urgency: str,
) -> None:
    """
    Delayed RCA trigger task.

    This task is scheduled with a delay after incident.triggered to allow time
    for custom field updates (like runbook) to arrive. After the delay, it checks
    if a runbook was added and starts RCA with or without it.
    """
    from utils.db.connection_pool import db_pool
    from routes.pagerduty.runbook_utils import (
        extract_runbook_url,
        fetch_runbook_content,
    )
    from chat.background.rca_dispatch import FAILED as RCA_FAILED, dispatch_alert_rca

    logger.info(
        "[PAGERDUTY][RCA-DELAYED] Starting delayed RCA check for incident %s (db_id=%s)",
        incident_id,
        incident_db_id,
    )

    try:
        # Check if RCA was already triggered by checking the incident's aurora_chat_session_id
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                org_id = set_rls_context(cursor, conn, user_id, log_prefix="[PAGERDUTY][RCA-DELAYED]")
                if not org_id:
                    return

                cursor.execute(
                    """
                    SELECT aurora_chat_session_id FROM incidents
                    WHERE id = %s AND user_id = %s
                    """,
                    (incident_db_id, user_id),
                )
                row = cursor.fetchone()
                
                if not row:
                    logger.warning(
                        "[PAGERDUTY][RCA-DELAYED] Incident %s not found, skipping",
                        incident_db_id,
                    )
                    return
                
                if row[0]:  # aurora_chat_session_id exists
                    logger.info(
                        "[PAGERDUTY][RCA-DELAYED] RCA already exists for incident %s (session=%s), skipping",
                        incident_id,
                        row[0],
                    )
                    return

                # Fetch latest incident metadata to check for runbook
                cursor.execute(
                    """
                    SELECT alert_metadata FROM incidents WHERE id = %s
                    """,
                    (incident_db_id,),
                )
                result = cursor.fetchone()
                if not result:
                    logger.warning(
                        "[PAGERDUTY][RCA-DELAYED] Incident %s not found", incident_db_id
                    )
                    return

                metadata = result[0] or {}

                # Check for runbook in custom fields
                custom_fields = metadata.get("customFields", {})
                runbook_url = custom_fields.get("runbook_link")

                # Fetch and consolidate ALL events for full incident data
                from routes.pagerduty.runbook_utils import (
                    fetch_and_consolidate_pagerduty_events,
                )

                consolidated_payload = fetch_and_consolidate_pagerduty_events(
                    user_id, incident_id, cursor
                )

                # Build RCA prompt from consolidated data
                if consolidated_payload:
                    try:
                        if isinstance(consolidated_payload, str):
                            consolidated_payload = json.loads(consolidated_payload)

                        event_data = consolidated_payload.get("event", {})
                        incident_data = event_data.get("data", {})
                        rca_prompt, rail_text = build_rca_prompt(
                            "pagerduty", incident_title, incident_data, user_id=user_id
                        )
                    except (json.JSONDecodeError, KeyError, TypeError) as e:
                        rca_prompt = (
                            f"PagerDuty incident #{incident_number}: {incident_title}"
                        )
                        rail_text = f"PagerDuty incident #{incident_number}: {incident_title}"
                        logger.warning(
                            "[PAGERDUTY][RCA-DELAYED] Failed to parse consolidated payload: %s",
                            e,
                        )
                else:
                    rca_prompt = (
                        f"PagerDuty incident #{incident_number}: {incident_title}"
                    )
                    rail_text = f"PagerDuty incident #{incident_number}: {incident_title}"

                # Try to fetch and attach runbook if available
                if runbook_url:
                    runbook_content = fetch_runbook_content(runbook_url)
                    if runbook_content:
                        rca_prompt = f"=== RUNBOOK ===\n{runbook_content}\n\n=== INCIDENT DETAILS ===\n{rca_prompt}"
                        logger.info(
                            "[PAGERDUTY][RCA-DELAYED] Runbook attached to RCA for incident %s",
                            incident_id,
                        )
                    else:
                        logger.info(
                            "[PAGERDUTY][RCA-DELAYED] Runbook URL provided but content unavailable, proceeding anyway"
                        )
                else:
                    logger.info(
                        "[PAGERDUTY][RCA-DELAYED] No runbook found after delay, proceeding with RCA without runbook"
                    )

                # Reads above hold no locks; end the transaction before the
                # dispatcher takes the incident row on its own connection.
                conn.commit()

                # Start now if the org has budget, otherwise queue on the incident
                outcome = dispatch_alert_rca(
                    user_id=user_id,
                    incident_id=incident_db_id,
                    source="pagerduty",
                    prompt=rca_prompt,
                    rail_text=rail_text,
                    trigger_metadata={
                        "source": "pagerduty",
                        "incident_id": incident_id,
                        "incident_number": incident_number,
                        "urgency": incident_urgency,
                    },
                    session_title=f"RCA: {incident_title}",
                    log_prefix="[PAGERDUTY][RCA-DELAYED]",
                )
                if outcome == RCA_FAILED:
                    # Nothing was started or queued (a temporary DB error). This
                    # task is keyed on the incident, so retrying it is safe.
                    raise RuntimeError("RCA dispatch failed; retrying")

    except Exception as exc:
        logger.exception(
            "[PAGERDUTY][RCA-DELAYED] Failed to trigger delayed RCA for incident %s",
            incident_id,
        )
        raise self.retry(exc=exc)


@celery_app.task(
    bind=True, max_retries=3, default_retry_delay=30, name="pagerduty.process_event"
)
def process_pagerduty_event(
    self,
    raw_payload: Dict[str, Any],
    event_data: Dict[str, Any],
    metadata: Optional[Dict[str, Any]] = None,
    user_id: Optional[str] = None,
) -> None:
    """Background processor for PagerDuty V3 webhook events.

    Args:
        raw_payload: Complete V3 webhook payload (stored as-is for display)
        event_data: V3 event object from payload["event"]
        metadata: Request metadata (headers, IP, etc.)
        user_id: Aurora user ID
    """
    received_at = datetime.now(timezone.utc)

    try:
        if not user_id:
            return

        from utils.db.connection_pool import db_pool

        # Extract V3 event type and incident data
        event_type = event_data.get("event_type", "")

        # Handle custom field updates separately
        if event_type == "incident.custom_field_values.updated":
            _process_custom_field_update(user_id, event_data, raw_payload, received_at)
            return

        # In V3, event_data["data"] IS the incident object
        incident = event_data.get("data", {})

        incident_id = incident.get("id")
        incident_number = incident.get("number")

        if not incident_number and incident_id:
            try:
                incident_number = _retrieve_incident_number(user_id, incident_id)
            except Exception as e:
                logger.error(
                    "Failed to retrieve incident number for PagerDuty incident",
                    extra={
                        "user_id": user_id,
                        "incident_id": incident_id,
                        "error": str(e),
                        "error_type": type(e).__name__,
                    },
                    exc_info=True,
                )

        if not incident_number:
            return

        # Extract V3 incident fields
        incident_title = incident.get("title", "Untitled Incident")
        incident_status = incident.get("status", "unknown")
        incident_urgency = incident.get("urgency", "unknown")
        service = incident.get("service", {})
        service_name = _extract_service_name(incident)
        service_id = service.get("id") if isinstance(service, dict) else None

        # Store the complete V3 webhook payload
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                org_id = set_rls_context(cursor, conn, user_id, log_prefix="[PAGERDUTY]")
                if not org_id:
                    return

                cursor.execute(
                    """
                    INSERT INTO pagerduty_events 
                    (user_id, org_id, event_type, incident_id, incident_title, incident_status, 
                     incident_urgency, service_name, service_id, payload, received_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        user_id,
                        org_id,
                        event_type,
                        incident_id,
                        incident_title,
                        incident_status,
                        incident_urgency,
                        service_name,
                        service_id,
                        json.dumps(raw_payload),
                        received_at,
                    ),
                )
                event_result = cursor.fetchone()
                event_db_id = event_result[0] if event_result else None
                conn.commit()

                if not event_db_id:
                    return

                alert_fired_at = None
                pd_created_at = incident.get("created_at")
                if pd_created_at:
                    try:
                        alert_fired_at = datetime.fromisoformat(pd_created_at.replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        # Non-fatal: alert_fired_at stays None and MTTD just becomes
                        # unavailable for this incident.
                        logger.debug(
                            "[PAGERDUTY] Could not parse created_at=%r; leaving alert_fired_at=None",
                            pd_created_at,
                        )

                severity = _extract_severity(incident)
                aurora_status = _normalize_incident_status(incident_status)
                event_at = _event_time(event_data, received_at)

                existing_metadata, precedes_resolve = _existing_incident(
                    cursor, user_id, incident_number, event_at
                )
                if precedes_resolve and aurora_status != "resolved":
                    # A late or repeated copy of an event from before the
                    # resolve. Stopping here also keeps a repeated trigger
                    # from being correlated or investigated a second time.
                    logger.info("[PAGERDUTY] Ignoring an event from before its incident was resolved")
                    return

                # Build new metadata, preserving existing custom fields
                alert_metadata = {
                    "incidentId": incident_id,  # Store incident ID for matching custom field updates
                    "incidentUrl": incident.get("html_url"),
                    "source_post_at": pd_created_at,
                    "urgency": incident_urgency,
                    "acknowledged": incident_status == "acknowledged",
                }
                if incident_key := incident.get("incident_key"):
                    alert_metadata["incidentKey"] = incident_key
                if priority := incident.get("priority"):
                    alert_metadata["priority"] = (
                        priority.get("summary")
                        if isinstance(priority, dict)
                        else str(priority)
                    )
                if body := incident.get("body", {}).get("details"):
                    alert_metadata["description"] = body

                # Preserve existing custom fields (e.g., runbook_link from custom field updates)
                if "customFields" in existing_metadata:
                    alert_metadata["customFields"] = existing_metadata["customFields"]

                # Preserve the live-mode correlation hint stamped at
                # incident.triggered: later lifecycle events (ack/resolve)
                # rebuild alert_metadata and the upsert overwrites the row,
                # which would erase the hint before the recurrence agent
                # reads it at investigation completion.
                if "correlation_hint" in existing_metadata:
                    alert_metadata["correlation_hint"] = existing_metadata["correlation_hint"]

                if event_type == _TRIGGERED:
                    try:
                        correlator = AlertCorrelator()
                        correlation_result = correlator.correlate(
                            cursor=cursor,
                            user_id=user_id,
                            source_type="pagerduty",
                            source_alert_id=event_db_id,
                            alert_title=incident_title,
                            alert_service=service_name,
                            alert_severity=severity,
                            alert_metadata=alert_metadata,
                            org_id=org_id,
                        )

                        if correlation_result.is_correlated and apply_correlation_outcome(
                            cursor=cursor,
                            user_id=user_id,
                            incident_id=correlation_result.incident_id,
                            source_type="pagerduty",
                            source_alert_id=event_db_id,
                            alert_title=incident_title,
                            alert_service=service_name,
                            alert_severity=severity,
                            correlation_result=correlation_result,
                            alert_metadata=alert_metadata,
                            raw_payload=raw_payload,
                            org_id=org_id,
                        ):
                            conn.commit()
                            return
                    except Exception as corr_exc:
                        logger.warning(
                            "[PAGERDUTY] Correlation check failed, proceeding with normal flow: %s",
                            corr_exc,
                        )

                upserted = _upsert_incident(
                    cursor,
                    user_id=user_id,
                    org_id=org_id,
                    incident_number=incident_number,
                    title=incident_title,
                    service=service_name,
                    severity=severity,
                    event_status=aurora_status,
                    event_at=event_at,
                    received_at=received_at,
                    alert_metadata=alert_metadata,
                    alert_fired_at=alert_fired_at,
                )
                incident_db_id = upserted.incident_id
                incident_was_inserted = upserted.inserted
                previous_status = upserted.previous_status
                # What the row now holds, which is not always what the event
                # said: an acknowledge leaves an analyzed incident analyzed.
                written_status = upserted.status
                conn.commit()

                if written_status == "resolved" and aurora_status != "resolved":
                    # Resolved between the check above and the upsert, which
                    # then left it resolved: the same late event. Judged on
                    # the status written, since the status read before it can
                    # predate a resolve committed in between.
                    return

                if event_type == _TRIGGERED:
                    try:
                        cursor.execute(
                            """INSERT INTO incident_alerts
                               (user_id, org_id, incident_id, source_type, source_alert_id, alert_title, alert_service,
                                alert_severity, correlation_strategy, correlation_score, alert_metadata)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                            (
                                user_id,
                                org_id,
                                incident_db_id,
                                "pagerduty",
                                event_db_id,
                                incident_title,
                                service_name,
                                severity,
                                "primary",
                                1.0,
                                json.dumps(alert_metadata),
                            ),
                        )
                        cursor.execute(
                            "UPDATE incidents SET affected_services = ARRAY[%s] WHERE id = %s",
                            (service_name, incident_db_id),
                        )
                        conn.commit()
                    except Exception as e:
                        logger.warning(
                            "[PAGERDUTY] Failed to record primary alert: %s", e
                        )

                # Record a lifecycle row only on a real state change so retried webhooks
                # don't bloat the timeline. Reuse the vocabulary established in
                # server/routes/incidents_routes.py: 'created', 'resolved',
                # 'status_changed' — keep the specific status values in
                # previous_value / new_value rather than inventing new event types.
                if incident_db_id:
                    lifecycle_writes = []
                    if incident_was_inserted and event_type == _TRIGGERED:
                        lifecycle_writes.append(("created", None, "investigating"))
                    elif previous_status is not None and previous_status != written_status:
                        ev_name = "resolved" if written_status == "resolved" else "status_changed"
                        lifecycle_writes.append((ev_name, previous_status, written_status))

                    for ev_type, prev_val, new_val in lifecycle_writes:
                        try:
                            cursor.execute("SAVEPOINT sp_incident_lifecycle")
                            cursor.execute(
                                """INSERT INTO incident_lifecycle_events
                                   (incident_id, user_id, org_id, event_type, previous_value, new_value)
                                   VALUES (%s, %s, %s, %s, %s, %s)""",
                                (incident_db_id, user_id, org_id, ev_type, prev_val, new_val),
                            )
                            cursor.execute("RELEASE SAVEPOINT sp_incident_lifecycle")
                            conn.commit()
                        except Exception as e:
                            try:
                                cursor.execute("ROLLBACK TO SAVEPOINT sp_incident_lifecycle")
                            except Exception as rb_exc:
                                logger.debug(
                                    "[PAGERDUTY] Rollback to sp_incident_lifecycle failed for incident %s: %s",
                                    incident_db_id, rb_exc,
                                )
                            logger.warning(
                                "[PAGERDUTY] Failed to record lifecycle %s event for incident %s: %s",
                                ev_type, incident_db_id, e,
                            )

                if incident_db_id:
                    if event_type == _TRIGGERED:
                        logger.info(
                            "[PAGERDUTY][WEBHOOK] Created/updated incident %s for triggered event %s",
                            incident_db_id,
                            event_db_id,
                        )
                    else:
                        logger.info(
                            "[PAGERDUTY][WEBHOOK] Updated incident %s for event %s (type=%s)",
                            incident_db_id,
                            event_db_id,
                            event_type,
                        )

                    # Notify SSE connections about incident update
                    try:
                        from routes.incidents_sse import (
                            broadcast_incident_update_to_user_connections,
                        )

                        broadcast_incident_update_to_user_connections(
                            user_id,
                            {
                                "type": "incident_update",
                                "incident_id": str(incident_db_id),
                                "source": "pagerduty",
                            },
                            org_id=org_id,
                        )
                    except Exception as e:
                        logger.warning(
                            f"[PAGERDUTY][WEBHOOK] Failed to notify SSE: {e}"
                        )

                    # Only trigger summary generation and RCA for new incidents (incident.triggered)
                    # For acknowledged/resolved events, we just update the status without regenerating summaries
                    if event_type == _TRIGGERED:
                        # Trigger summary generation only for new incidents
                        from chat.background.summarization import (
                            generate_incident_summary,
                        )

                        generate_incident_summary.delay(
                            incident_id=str(incident_db_id),
                            user_id=user_id,
                            source_type="pagerduty",
                            alert_title=incident_title or "Unknown Incident",
                            severity=severity,
                            service=service_name,
                            raw_payload=raw_payload,
                            alert_metadata=alert_metadata,
                        )

                        # Schedule delayed RCA trigger to wait for potential runbook custom field update
                        if _should_trigger_background_chat(user_id, event_type):
                            logger.info(
                                "[PAGERDUTY][RCA-DELAYED] Scheduling RCA for incident %s with %d second delay to wait for runbook",
                                incident_id,
                                RUNBOOK_WAIT_DELAY,
                            )
                            trigger_delayed_rca.apply_async(
                                kwargs={
                                    "incident_db_id": str(incident_db_id),
                                    "user_id": user_id,
                                    "incident_id": incident_id,
                                    "incident_title": incident_title,
                                    "incident_number": incident_number,
                                    "incident_urgency": incident_urgency,
                                },
                                countdown=RUNBOOK_WAIT_DELAY,
                            )
                    else:
                        logger.debug(
                            "[PAGERDUTY][WEBHOOK] Skipping summary generation and RCA for event type %s (only triggered events create new incidents)",
                            event_type,
                        )

    except Exception as exc:
        raise self.retry(exc=exc)
