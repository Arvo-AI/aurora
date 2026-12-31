"""Celery tasks for Datadog integrations."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from celery_config import celery_app
from chat.background.rca_prompt_builder import build_rca_prompt
from services.actions import alert_scan_action
from services.alert_sources.change import DATADOG_STATE
from services.alert_sources.ingest import _notify, _run_resolved_actions
from services.correlation.alert_correlator import AlertCorrelator
from services.correlation import apply_correlation_outcome
from utils.notifications import person_alerts

logger = logging.getLogger(__name__)


def _summarize_event(payload: Dict[str, Any]) -> str:
    title = (
        payload.get("title")
        or payload.get("event_title")
        or payload.get("event", {}).get("title")
        or "Datadog Event"
    )
    event_type = (
        payload.get("event_type")
        or payload.get("alert_type")
        or payload.get("alert_transition", {}).get("new_status")
    )
    status = payload.get("status") or payload.get("alert_type") or payload.get("state")
    monitor_id = payload.get("monitor_id") or payload.get("alert_id")
    parts = [title]
    if event_type:
        parts.append(f"[{event_type}]")
    if status:
        parts.append(f"status={status}")
    if monitor_id:
        parts.append(f"monitor={monitor_id}")
    return " ".join(parts)


def _safe_json_dump(data: Dict[str, Any]) -> str:
    try:
        return json.dumps(data, ensure_ascii=False)
    except Exception:  # pragma: no cover - defensive
        return str(data)


def _should_trigger_background_chat(user_id: str, payload: Dict[str, Any]) -> bool:
    """Determine if a background chat should be triggered for this alert.

    Args:
        user_id: The user ID receiving the alert
        payload: The Datadog alert payload

    Returns:
        True if a background chat should be triggered
    """
    # Check user preference for automated RCA
    # from utils.auth.stateless_auth import get_user_preference
    # rca_enabled = get_user_preference(user_id, "automated_rca_enabled", default=False)
    #
    # if not rca_enabled:
    #     logger.debug("[DATADOG] Skipping background RCA - disabled in user preferences for user %s", user_id)
    #     return False

    # Always trigger RCA for any webhook received
    return True


def _extract_severity(payload: Dict[str, Any]) -> str:
    """Extract severity from Datadog event payload.

    Datadog uses $ALERT_TYPE for severity indication:
    - error: critical severity
    - warning: high severity
    - info: low severity
    - success: low severity
    """
    alert_type = payload.get("alert_type", "").lower()
    if alert_type == "error":
        return "critical"
    elif alert_type == "warning":
        return "high"
    elif alert_type in ("info", "success"):
        return "low"

    return "unknown"


def _extract_service(payload: Dict[str, Any]) -> str:
    """Extract service name from Datadog payload."""
    # Try various fields
    tags = payload.get("tags", [])

    # Handle tags as string (comma-separated) or list
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]

    for tag in tags:
        if isinstance(tag, str) and tag.startswith("service:"):
            return tag.split(":", 1)[1][:255]

    # Fallback to hostname or service field, but NOT title (to avoid duplication)
    service = payload.get("hostname") or payload.get("host") or payload.get("service")
    return str(service)[:255] if service else "unknown"


def _close_recovered(cursor, user_id: str, org_id: str, title: str, alert_id: Any, at: Optional[datetime]) -> list:
    """Resolve the open incidents this recovery is about: the same title but for its state. Returns their ids.

    Not one of another monitor with that name, one that fired after the recovery, or one that also
    holds another alert, which may still be firing.
    """
    cursor.execute(
        """WITH target AS (
               SELECT i.id, i.status FROM incidents i
               WHERE i.org_id = %(org)s AND i.source_type = 'datadog' AND i.status IN ('investigating', 'analyzed')
                 AND (regexp_replace(i.alert_title, %(state)s, '[') = regexp_replace(%(title)s, %(state)s, '[')
                      OR EXISTS (SELECT 1 FROM incident_alerts o WHERE o.incident_id = i.id AND o.source_type = 'datadog'
                                 AND regexp_replace(o.alert_title, %(state)s, '[') = regexp_replace(%(title)s, %(state)s, '[')))
                 AND COALESCE(i.alert_metadata->>'alertId' = %(alert)s, TRUE)
                 AND COALESCE(COALESCE(i.alert_fired_at, i.started_at) <= %(at)s, TRUE)
                 AND NOT EXISTS (SELECT 1 FROM incident_alerts o WHERE o.incident_id = i.id
                                 AND (o.source_type <> 'datadog' OR regexp_replace(o.alert_title, %(state)s, '[')
                                      <> regexp_replace(%(title)s, %(state)s, '['))
                                 -- Another group of it that has recovered too is over.
                                 AND NOT EXISTS (SELECT 1 FROM datadog_events e WHERE e.org_id = i.org_id AND o.source_type = 'datadog'
                                     AND e.received_at > o.received_at AND e.event_title LIKE '[Recovered%%'
                                     AND regexp_replace(e.event_title, %(state)s, '[') = regexp_replace(o.alert_title, %(state)s, '[')))
               FOR UPDATE OF i), done AS (
               UPDATE incidents SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
               FROM target WHERE incidents.id = target.id RETURNING incidents.id, target.status)
           INSERT INTO incident_lifecycle_events (incident_id, user_id, org_id, event_type, previous_value, new_value)
           SELECT id, %(user)s, %(org)s, 'resolved', status, 'resolved' FROM done RETURNING incident_id""",
        {"org": org_id, "user": user_id, "title": title, "state": DATADOG_STATE,
         "alert": str(alert_id) if alert_id else None, "at": at and at.replace(tzinfo=None)},
    )
    return [row[0] for row in cursor.fetchall()]


@celery_app.task(
    bind=True, max_retries=3, default_retry_delay=30, name="datadog.process_event"
)
def process_datadog_event(
    self,
    payload: Dict[str, Any],
    metadata: Optional[Dict[str, Any]] = None,
    user_id: Optional[str] = None,
) -> None:
    """Background processor for Datadog webhook payloads."""
    summary = _summarize_event(payload)
    logger.info("[DATADOG][WEBHOOK][USER:%s] %s", user_id or "unknown", summary)
    logger.debug("[DATADOG][WEBHOOK] payload=%s", _safe_json_dump(payload))

    try:
        if not user_id:
            logger.warning("[DATADOG][WEBHOOK] Missing user_id; skipping persistence")
            return

        from utils.db.connection_pool import db_pool

        event_type = payload.get("event_type") or payload.get("alert_type")
        event_title = (
            payload.get("title")
            or payload.get("event_title")
            or payload.get("event", {}).get("title")
        )
        status = (
            payload.get("status") or payload.get("state") or payload.get("alert_type")
        )
        scope = payload.get("scope") or payload.get("event", {}).get("scope")

        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                from utils.auth.stateless_auth import set_rls_context
                org_id = set_rls_context(cursor, conn, user_id, log_prefix="[DATADOG][WEBHOOK]")
                if not org_id:
                    return

                received_at = datetime.now(timezone.utc)

                alert_fired_at = None
                date_happened = payload.get("date_happened") or payload.get("last_updated")
                if date_happened and isinstance(date_happened, (int, float)):
                    alert_fired_at = datetime.fromtimestamp(date_happened, tz=timezone.utc)

                cursor.execute(
                    """
                    INSERT INTO datadog_events (user_id, org_id, event_type, event_title, status, scope, payload, received_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        user_id,
                        org_id,
                        event_type,
                        event_title,
                        status,
                        scope,
                        json.dumps(payload),
                        received_at,
                    ),
                )
                event_result = cursor.fetchone()
                event_id = event_result[0] if event_result else None
                conn.commit()

                if not event_id:
                    logger.error(
                        "[DATADOG][WEBHOOK] Failed to get event_id for user %s", user_id
                    )
                    return

                logger.info("[DATADOG][WEBHOOK] Stored event for user %s", user_id)

                if (event_title or "").startswith("[Recovered") and (
                        # Nobody gets a second text about what is over.
                        alert_scan_action.is_on(cursor, org_id) or person_alerts.is_on(org_id)):
                    closed = _close_recovered(cursor, user_id, org_id, event_title, payload.get("alert_id"), alert_fired_at)
                    conn.commit()
                    for incident_id in closed:
                        _notify(user_id, org_id, incident_id, "datadog")
                    if closed:
                        _run_resolved_actions(user_id, org_id, closed, "[DATADOG][WEBHOOK]")
                    return

                # Create incident record
                severity = _extract_severity(payload)
                service = _extract_service(payload)

                # Build alert metadata with Datadog-specific fields
                alert_metadata = {}
                if payload.get("alert_id") or payload.get("id"):
                    alert_metadata["alertId"] = str(
                        payload.get("alert_id") or payload.get("id")
                    )
                if payload.get("metric"):
                    alert_metadata["metric"] = payload.get("metric")
                if payload.get("query"):
                    alert_metadata["query"] = payload.get("query")
                hostname = payload.get("hostname") or payload.get("host")
                if hostname:
                    alert_metadata["hostname"] = hostname
                tags = payload.get("tags") or payload.get("scope")
                if tags:
                    alert_metadata["tags"] = tags
                if payload.get("body") or payload.get("message"):
                    alert_metadata["message"] = payload.get("body") or payload.get(
                        "message"
                    )
                if payload.get("link") or payload.get("url"):
                    alert_metadata["alertUrl"] = payload.get("link") or payload.get(
                        "url"
                    )
                if payload.get("priority"):
                    alert_metadata["priority"] = payload.get("priority")
                if payload.get("snapshot"):
                    alert_metadata["snapshotUrl"] = payload.get("snapshot")

                try:
                    correlator = AlertCorrelator()
                    correlation_result = correlator.correlate(
                        cursor=cursor,
                        user_id=user_id,
                        source_type="datadog",
                        source_alert_id=event_id,
                        alert_title=event_title,
                        alert_service=service,
                        alert_severity=severity,
                        alert_metadata=alert_metadata,
                        org_id=org_id,
                    )

                    if correlation_result.is_correlated and apply_correlation_outcome(
                        cursor=cursor,
                        user_id=user_id,
                        incident_id=correlation_result.incident_id,
                        source_type="datadog",
                        source_alert_id=event_id,
                        alert_title=event_title,
                        alert_service=service,
                        alert_severity=severity,
                        correlation_result=correlation_result,
                        alert_metadata=alert_metadata,
                        raw_payload=payload,
                        org_id=org_id,
                    ):
                        conn.commit()
                        return
                except Exception as corr_exc:
                    logger.warning(
                        "[DATADOG] Correlation check failed, proceeding with normal flow: %s",
                        corr_exc,
                    )

                cursor.execute(
                    """
                    INSERT INTO incidents
                    (user_id, org_id, source_type, source_alert_id, alert_title, alert_service,
                     severity, status, started_at, alert_metadata, alert_fired_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (org_id, source_type, source_alert_id, user_id) DO UPDATE
                    SET updated_at = CURRENT_TIMESTAMP,
                        started_at = CASE
                            WHEN incidents.status != 'analyzed' THEN EXCLUDED.started_at
                            ELSE incidents.started_at
                        END,
                        alert_metadata = EXCLUDED.alert_metadata,
                        alert_fired_at = COALESCE(EXCLUDED.alert_fired_at, incidents.alert_fired_at)
                    RETURNING id, (xmax = 0) AS inserted
                    """,
                    (
                        user_id,
                        org_id,
                        "datadog",
                        event_id,
                        event_title,
                        service,
                        severity,
                        "investigating",
                        received_at,
                        json.dumps(alert_metadata),
                        alert_fired_at,
                    ),
                )
                incident_row = cursor.fetchone()
                incident_id = incident_row[0] if incident_row else None
                incident_was_inserted = bool(incident_row[1]) if incident_row else False
                conn.commit()

                try:
                    cursor.execute(
                        """INSERT INTO incident_alerts
                           (user_id, org_id, incident_id, source_type, source_alert_id, alert_title, alert_service,
                            alert_severity, correlation_strategy, correlation_score, alert_metadata)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (
                            user_id,
                            org_id,
                            incident_id,
                            "datadog",
                            event_id,
                            event_title,
                            service,
                            severity,
                            "primary",
                            1.0,
                            json.dumps(alert_metadata),
                        ),
                    )
                    cursor.execute(
                        "UPDATE incidents SET affected_services = ARRAY[%s] WHERE id = %s",
                        (service, incident_id),
                    )
                    conn.commit()
                except Exception as e:
                    logger.warning("[DATADOG] Failed to record primary alert: %s", e)

                # Record lifecycle event only on fresh inserts so redelivered
                # webhooks don't append duplicate 'created' rows.
                if incident_id and incident_was_inserted:
                    try:
                        cursor.execute("SAVEPOINT sp_incident_lifecycle")
                        cursor.execute(
                            """INSERT INTO incident_lifecycle_events
                               (incident_id, user_id, org_id, event_type, new_value)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (incident_id, user_id, org_id, 'created', 'investigating'),
                        )
                        cursor.execute("RELEASE SAVEPOINT sp_incident_lifecycle")
                        conn.commit()
                    except Exception as e:
                        try:
                            cursor.execute("ROLLBACK TO SAVEPOINT sp_incident_lifecycle")
                        except Exception as rb_exc:
                            logger.debug(
                                "[DATADOG] Rollback to sp_incident_lifecycle failed for incident %s: %s",
                                incident_id, rb_exc,
                            )
                        logger.warning(
                            "[DATADOG] Failed to record lifecycle 'created' event for incident %s: %s",
                            incident_id, e,
                        )

                if incident_id:
                    logger.info(
                        "[DATADOG][WEBHOOK] Created incident %s for event %s",
                        incident_id,
                        event_id,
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
                                "incident_id": str(incident_id),
                                "source": "datadog",
                            },
                            org_id=org_id,
                        )
                    except Exception as e:
                        logger.warning(f"[DATADOG][WEBHOOK] Failed to notify SSE: {e}")

                    # Trigger summary generation
                    from chat.background.summarization import generate_incident_summary

                    generate_incident_summary.delay(
                        incident_id=str(incident_id),
                        user_id=user_id,
                        source_type="datadog",
                        alert_title=event_title or "Unknown Event",
                        severity=severity,
                        service=service,
                        raw_payload=payload,
                        alert_metadata=alert_metadata,
                    )

                    # Trigger background chat for RCA if enabled
                    if _should_trigger_background_chat(user_id, payload):
                        try:
                            from chat.background.rca_dispatch import dispatch_alert_rca

                            # Build comprehensive RCA prompt with provider context
                            rca_prompt, rail_text = build_rca_prompt(
                                "datadog", event_title, payload, user_id=user_id
                            )
                            dispatch_alert_rca(
                                user_id=user_id,
                                incident_id=incident_id,
                                source="datadog",
                                prompt=rca_prompt,
                                rail_text=rail_text,
                                trigger_metadata={
                                    "source": "datadog",
                                    "monitor_id": payload.get("monitor_id")
                                    or payload.get("alert_id"),
                                    "status": status,
                                },
                                session_title=f"RCA: {event_title or 'Datadog Alert'}",
                                log_prefix="[DATADOG][WEBHOOK]",
                            )
                        except Exception as e:
                            logger.error(
                                "[DATADOG][WEBHOOK] Failed to trigger RCA: %s", e
                            )

    except Exception as exc:
        logger.exception("[DATADOG][WEBHOOK] Failed to process webhook payload")
        raise self.retry(exc=exc)
