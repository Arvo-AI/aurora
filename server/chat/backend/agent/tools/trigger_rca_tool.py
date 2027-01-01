"""
Trigger RCA Tool

LLM-callable tool that creates an incident and dispatches a full automated RCA
investigation using all connected integrations. Can be invoked from any agent
session (interactive chat, Slack, MCP, etc.).
"""

import json
import logging
import zlib
from datetime import datetime
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class TriggerRCAArgs(BaseModel):
    """Arguments for triggering an RCA investigation."""

    issue_description: str = Field(
        description="What the user described — the operational issue or symptoms they're seeing"
    )
    title: str = Field(
        default="",
        description="Short incident title, e.g. 'High CPU on prod API servers'",
    )
    service: str = Field(
        default="",
        description="Affected service if identifiable from the user's message",
    )
    severity: str = Field(
        default="medium",
        description="Inferred severity: critical, high, medium, or low",
    )


def trigger_rca(
    issue_description: str,
    title: str = "",
    service: str = "",
    severity: str = "medium",
    user_id: str | None = None,
    session_id: str | None = None,
    expected_org_id: str | None = None,
    dedupe_key: str | None = None,
    source_type: str = "chat",
    by_aurora: bool = False,
    **kwargs,
) -> str:
    """
    Trigger a full background RCA investigation.

    Creates an incident, broadcasts an SSE update, and dispatches the background
    RCA pipeline (same one used by webhook-triggered alerts) with all connected
    integrations auto-discovered.

    Args:
        issue_description: What the user described
        title: Short incident title (LLM-derived)
        service: Affected service if identifiable
        severity: critical/high/medium/low
        user_id: Injected by context wrapper
        session_id: Injected by context wrapper

    Returns:
        JSON string with incident_id and session_id, or error message
    """
    if not user_id:
        return json.dumps({"error": "No user context available. Cannot trigger RCA."})

    issue_description = (issue_description or "").strip()
    if not issue_description:
        return json.dumps({"error": "issue_description must be non-empty."})

    # expected_org_id, dedupe_key, source_type and by_aurora are for internal callers;
    # none is in the tool's argument schema, so an agent cannot set them. by_aurora:
    # a check or monitor found the problem in a run no person asked for.
    #
    # The incident is created in whatever org *user_id* resolves to here. A
    # caller acting for a specific org (a detection check opening a case) names
    # it, and the call is refused rather than landing that org's details in
    # another one if the user has since moved.
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context

    org_id = get_org_id_for_user(user_id)
    if not org_id:
        return json.dumps({"error": "Could not resolve organization for user."})
    if expected_org_id and org_id != expected_org_id:
        return json.dumps({"error": "User is not in the organization this incident is for."})

    from utils.run_identity import started_by_aurora
    try:
        from chat.backend.agent.tools.cloud_tools import get_state_context
        state = get_state_context()
        # The agent opened this itself, in a run nobody asked for. An internal
        # caller (one with a dedupe_key) says so with by_aurora instead.
        if dedupe_key is None:
            by_aurora = by_aurora or started_by_aurora(getattr(state, "trigger_metadata", None))
        # Block nested RCA only — background Slack/Celery sessions without an
        # active incident investigation may still trigger a new RCA.
        if (
            state
            and getattr(state, "is_background", False)
            and getattr(state, "incident_id", None)
        ):
            return json.dumps({
                "error": "Cannot trigger RCA from within a background RCA session. "
                "Nested RCA is not supported — finish the current investigation first."
            })
    except Exception as e:
        logger.warning(f"[TriggerRCA] Could not check background state, allowing: {e}")

    try:
        from chat.background.task import is_background_chat_allowed
        from services.actions.monitor_incidents import MONITOR_SOURCE
        # A monitor's incident comes from a run that already took its slot. Charged a
        # second one, a failure that wakes many monitors at once loses incidents to it.
        if source_type != MONITOR_SOURCE and not is_background_chat_allowed(user_id):
            return json.dumps({
                "error": "Rate limited — too many RCA investigations in the last 5 minutes. "
                "Please wait a moment and try again."
            })
    except Exception as e:
        logger.warning(f"[TriggerRCA] Rate limit check failed: {e}")
        return json.dumps({
            "error": "Rate limit check unavailable — please try again shortly."
        })

    incident_title = (title or f"User-reported: {issue_description[:80]}")[:200]
    severity = severity.lower() if severity else "medium"
    if severity not in ("critical", "high", "medium", "low"):
        severity = "medium"

    now = datetime.now()
    timestamp_str = now.isoformat()
    # With a dedupe_key the id is stable, so a caller that retries after a crash
    # gets the incident it already created instead of a second one.
    identity = dedupe_key or f"{timestamp_str}:{user_id}:{issue_description}"
    source_alert_id = zlib.crc32(identity.encode()) & 0x7FFFFFFF

    alert_metadata = {
        "user_description": issue_description,
        "service": service,
        "triggered_from_session": session_id,
        "triggered_at": timestamp_str,
    }
    from utils.auth.connector_access import aurora_run_marks, pinned_roles, running_as_aurora
    as_general_viewer = pinned_roles() is not None
    # Aurora's access, and held to the person who asked when the run this comes from is.
    access_marks = {}
    if as_general_viewer:
        access_marks = {"access_as": "general_viewer"}
    elif running_as_aurora():
        access_marks = aurora_run_marks()
    # Kept on the incident: a continuation of its investigation has the same access.
    alert_metadata.update(access_marks)

    from utils.db.connection_pool import db_pool

    incident_id = None
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[TriggerRCA]")
                cursor.execute(
                    """INSERT INTO incidents
                       (user_id, org_id, source_type, source_alert_id, alert_title,
                        alert_service, severity, status, started_at, alert_metadata)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (org_id, source_type, source_alert_id, user_id) DO UPDATE
                       SET updated_at = CURRENT_TIMESTAMP,
                           alert_metadata = EXCLUDED.alert_metadata
                       RETURNING id, (xmax = 0) AS inserted, rca_celery_task_id""",
                    (
                        user_id, org_id, source_type, source_alert_id, incident_title,
                        service or "unknown", severity, "investigating",
                        # by_aurora is for the audit log (routes/audit_routes.py).
                        now, json.dumps({**alert_metadata, "by_aurora": by_aurora}),
                    ),
                )
                incident_row = cursor.fetchone()
                incident_id = str(incident_row[0]) if incident_row else None
                already_running = bool(
                    dedupe_key and incident_row and not incident_row[1] and incident_row[2]
                )
            conn.commit()
        if already_running:
            # A retry for an incident whose investigation was already started.
            return json.dumps({"status": "ok", "incident_id": incident_id, "existing": True})
    except Exception as e:
        logger.exception(f"[TriggerRCA] Failed to create incident: {e}")
        return json.dumps({"error": "Failed to create incident due to an internal error."})

    if not incident_id:
        return json.dumps({"error": "Failed to create incident — no ID returned"})

    logger.info(
        f"[TriggerRCA] Created incident {incident_id} for user {user_id} "
        f"(source_alert_id={source_alert_id})"
    )

    try:
        from routes.incidents_sse import broadcast_incident_update_to_user_connections
        broadcast_incident_update_to_user_connections(
            user_id,
            {"type": "incident_update", "incident_id": incident_id, "source": "chat"},
            org_id=org_id,
        )
    except Exception as e:
        logger.warning(f"[TriggerRCA] Failed to broadcast SSE: {e}")

    try:
        from chat.background.summarization import generate_incident_summary
        generate_incident_summary.delay(
            incident_id=incident_id, user_id=user_id, source_type="chat",
            alert_title=incident_title, severity=severity,
            service=service or "unknown",
            raw_payload=alert_metadata, alert_metadata=alert_metadata,
        )
    except Exception as e:
        logger.warning(f"[TriggerRCA] Failed to enqueue summary: {e}")

    rca_session_id = None
    try:
        from chat.background.task import (
            create_background_chat_session,
            run_background_chat,
        )
        from chat.background.rca_prompt_builder import build_rca_prompt

        trigger_metadata = {"source": "chat", "incident_id": incident_id}
        if by_aurora:
            trigger_metadata["by_aurora"] = True
        # The child task is a new process, so the pin does not follow it.
        trigger_metadata.update(access_marks)

        chat_title = f"RCA: {incident_title}"
        rca_session_id = create_background_chat_session(
            user_id=user_id, title=chat_title,
            trigger_metadata=trigger_metadata, incident_id=incident_id,
        )

        # Small enough to always pass verbatim (no truncation/get_alert_field needed)
        payload: dict = {
            "title": incident_title,
            "status": "investigating",
            "description": issue_description,
            "service": service,
            "severity": severity,
        }

        rca_prompt, rail_text = build_rca_prompt(
            "chat", incident_title, payload, user_id=user_id,
        )

        task = run_background_chat.delay(
            user_id=user_id, session_id=rca_session_id,
            initial_message=rca_prompt, trigger_metadata=trigger_metadata,
            incident_id=incident_id,
            rail_text=rail_text,
        )

        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[TriggerRCA:store_task_id]")
                    cursor.execute(
                        "UPDATE incidents SET rca_celery_task_id = %s WHERE id = %s",
                        (task.id, incident_id),
                    )
                conn.commit()
        except Exception as e:
            logger.warning(f"[TriggerRCA] Failed to store task ID on incident: {e}")

        logger.info(
            f"[TriggerRCA] Dispatched background RCA session {rca_session_id} "
            f"(task_id={task.id}) for incident {incident_id}"
        )

    except Exception as e:
        logger.exception(f"[TriggerRCA] Failed to dispatch background RCA: {e}")
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[TriggerRCA:mark_failed]")
                    cursor.execute(
                        "UPDATE incidents SET status = 'failed' WHERE id = %s",
                        (incident_id,),
                    )
                conn.commit()
        except Exception:
            logger.warning(f"[TriggerRCA] Could not mark incident {incident_id} as failed")
        return json.dumps({
            "incident_id": incident_id,
            "error": "Incident created but RCA dispatch failed due to an internal error.",
        })

    return json.dumps({
        "status": "ok",
        "incident_id": incident_id,
        "rca_session_id": rca_session_id,
        "message": (
            "Incident created and full RCA investigation started. "
            "The investigation will run in the background using all connected integrations. "
            "You can track progress in the Incidents dashboard."
        ),
    })
