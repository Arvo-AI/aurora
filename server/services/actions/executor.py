"""Actions executor -- dispatches action runs as background chat sessions."""
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from services.actions import alert_scan_action
from services.actions.monitor_incidents import later_lines as incident_later_lines, raised as raised_incidents
from services.actions.monitor_study import first_run_lines, later_run_lines, saved_study
from services.actions.monitor_verdict import MONITOR_MODE, MUTED_BY, is_muted, marked_monitor, monitor_prompt_lines, monitors_are_actions
from services.actions.monitor_wake import SECOND_LOOK, SOURCE as CHECKS_SOURCE
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context

logger = logging.getLogger(__name__)


def dispatch_action(
    action_id: str,
    user_id: str,
    trigger_context: Optional[Dict[str, Any]] = None,
) -> str:
    """Dispatch an action as a background chat session. Returns run_id."""
    trigger_context = trigger_context or {}

    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            user_org_id = set_rls_context(cur, conn, user_id, log_prefix="[Actions:dispatch]")
            if not user_org_id:
                raise ValueError(f"Action {action_id} not found")
            # Scope by org explicitly: RLS is a no-op when the DB role bypasses it.
            cur.execute(
                "SELECT id, org_id, name, instructions, mode, trigger_config, enabled, system_key FROM actions "
                "WHERE id = %s AND org_id = %s",
                (action_id, user_org_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Action {action_id} not found")
            if not row[6] and trigger_context.get("source") in (CHECKS_SOURCE, SECOND_LOOK):
                # Paused since its checks asked for this run: a person can still run it by hand.
                raise ValueError(f"Action {action_id} is paused")
            if not row[6] and row[7] == alert_scan_action.SYSTEM_KEY:
                raise ValueError(f"Action {action_id} is off until an admin turns it on")
            action = {
                "id": str(row[0]),
                "org_id": row[1],
                "name": row[2],
                "instructions": row[3],
                "mode": row[4],
                "trigger_config": row[5],
            }
            if marked_monitor(row[5]):
                action["mark_serious"] = alert_scan_action.marks_serious(cur, row[1], row[5])
                action["quieted"] = is_muted(row[5]) and row[5].get(MUTED_BY) == "aurora"

    org_id = action["org_id"]
    is_monitor = marked_monitor(action.get("trigger_config"))
    if is_monitor and not monitors_are_actions():
        # Kept for when MONITORING_VERSION is actions again; on any other version it does not run.
        raise ValueError(f"Action {action_id} not found")

    from chat.background.task import is_background_chat_allowed
    if not is_background_chat_allowed(user_id):
        # A monitor that was never started leaves no run: an error row would replace
        # its last verdict and count as its last run when the schedule is worked out.
        if not is_monitor:
            _create_run(
                action_id, org_id, user_id,
                incident_id=trigger_context.get("incident_id"),
                trigger_context=trigger_context,
                status="error",
                error="Rate limited - too many background chats in the last 5 minutes",
            )
        raise ValueError("Rate limited")

    if trigger_context.get("incident_id"):
        trigger_context["incident"] = _load_incident_context(
            trigger_context["incident_id"], user_id
        )

    # A monitor's first run is the study, every later run is handed it.
    study = None
    trigger_context.pop("study", None)
    if is_monitor:
        study = saved_study(user_id, action)
        if study is None:
            trigger_context["study"] = True

    # A monitor's PROBLEM opens an incident: every run is handed what it raised before.
    raised = None
    if is_monitor:
        try:
            raised = raised_incidents(user_id, action_id)
        except Exception:
            logger.exception("[Actions] Could not load the incidents of monitor %s", action_id)

    full_prompt, rail_text = build_action_prompt(action, trigger_context, study, raised)

    run_id = _create_run(
        action_id, org_id, user_id,
        incident_id=trigger_context.get("incident_id"),
        trigger_context=trigger_context,
        status="pending",
    )

    from chat.background.task import (
        create_background_chat_session,
        run_background_chat,
    )

    trigger_meta = {
        "source": "action",
        "action_id": action_id,
        "run_id": run_id,
    }
    from utils.run_identity import PERSON_TRIGGERS
    # What started it (schedule, on_incident, ...). Absent when a person ran it.
    if trigger_context.get("source"):
        # The scan after a discovery someone caused is theirs too.
        caused = trigger_context.get("trigger")
        trigger_meta["trigger"] = caused if caused in PERSON_TRIGGERS else trigger_context["source"]
    # Read by the background task to pick the monitor model.
    if (action.get("trigger_config") or {}).get("monitor") is True:
        trigger_meta["monitor"] = True
        # The study run uses the main model, not the monitor model.
        if trigger_context.get("study") is True:
            trigger_meta["monitor_study"] = True
        # So does the run a check's fixer asked for (monitor_wake.look_again).
        if trigger_context.get("source") == SECOND_LOOK:
            trigger_meta["monitor_second_look"] = True

    try:
        session_id = create_background_chat_session(
            user_id=user_id,
            title=f"Action: {action['name']}",
            trigger_metadata=trigger_meta,
        )
    except Exception:
        _fail_start(run_id, user_id, is_monitor, "Failed to create chat session")
        raise

    # Stay pending until the worker starts. started_at is this insert, and the
    # stale sweep would otherwise count queue time as execution.
    _update_run(run_id, user_id, chat_session_id=session_id)

    try:
        run_background_chat.delay(
            user_id=user_id,
            session_id=session_id,
            initial_message=full_prompt,
            trigger_metadata=trigger_meta,
            mode=MONITOR_MODE if is_monitor else action["mode"],
            rail_text=rail_text,
            send_notifications=False,
            incident_id=trigger_context.get("incident_id"),
        )
    except Exception as e:
        _fail_start(run_id, user_id, is_monitor, f"Failed to enqueue: {e}", session_id)
        raise

    logger.info("[Actions] Dispatched action as run (session created)")
    return run_id


def dispatch_on_incident_actions(user_id: str, incident_id: str, timing: str = "immediate") -> None:
    """Dispatch enabled on_incident actions matching the given timing. Fire-and-forget."""
    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix="[Actions:on_incident]")
            if not org_id:
                return
            cur.execute(
                "SELECT id, trigger_config, system_key FROM actions "
                "WHERE trigger_type = 'on_incident' AND enabled = true AND org_id = %s",
                (org_id,),
            )
            rows = cur.fetchall()

    for action_id, trigger_config, system_key in rows:
        cfg = trigger_config or {}
        action_timing = cfg.get("timing", "immediate")

        # Wrong timing for this dispatch cycle
        if action_timing != timing:
            continue

        # Atomic dedup: advisory lock serializes concurrent dispatchers for the
        # same (action, incident) pair so the SELECT+INSERT is race-free.
        lock_key = int.from_bytes(
            hashlib.sha256(f"{action_id}:{incident_id}".encode()).digest()[:7],
            byteorder="big", signed=False,
        ) & 0x7FFFFFFFFFFFFFFF  # pg_advisory_xact_lock takes a bigint

        try:
            with db_pool.get_connection() as conn:
                with conn.cursor() as cur:
                    set_rls_context(cur, conn, user_id, log_prefix="[Actions:dedup]")
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                    cur.execute(
                        """SELECT 1 FROM action_runs
                           WHERE action_id = %s::uuid AND incident_id = %s::uuid
                             AND status IN ('pending', 'running')
                           LIMIT 1""",
                        (str(action_id), incident_id),
                    )
                    # Already has a pending/running run — skip
                    if cur.fetchone():
                        continue

                    if system_key == "generate_postmortem":
                        _dispatch_postmortem_via_action(user_id, incident_id)
                    else:
                        dispatch_action(
                            action_id=str(action_id),
                            user_id=user_id,
                            trigger_context={"source": "on_incident", "incident_id": incident_id},
                        )
        except Exception:
            logger.debug("[Actions] Failed to dispatch on_incident action %s", action_id)


def _dispatch_postmortem_via_action(user_id: str, incident_id: str) -> None:
    """Dispatch the postmortem system action with its special pre-reserve logic."""
    from services.actions.postmortem_action import dispatch_postmortem_action
    try:
        dispatch_postmortem_action(user_id, incident_id, trigger="on_incident")
    except ValueError:
        logger.info("[Actions] Postmortem action skipped for incident")


def build_action_prompt(
    action: Dict[str, Any],
    trigger_context: Dict[str, Any],
    study: Optional[str] = None,
    raised: Optional[list] = None,
) -> Tuple[str, str]:
    """Build (full_prompt, rail_text) for an action run.

    study is a monitor's saved study, for a run after its first.
    trigger_context["study"] marks the run that writes it.
    raised is the incidents the monitor's earlier runs opened, with what each investigation found.
    """
    rail_text = action["instructions"]

    parts = [
        f'You are executing an Aurora Action called "{action["name"]}".',
        "",
        "## Your Instructions",
        action["instructions"],
    ]

    ctx = _format_trigger_context(trigger_context)
    if ctx:
        parts += ["", "## Context", ctx]

    # A monitor changes nothing, so it is not told how to make changes: its own
    # guidelines are the Monitor section at the end.
    monitor = marked_monitor(action.get("trigger_config"))
    if not monitor:
        parts += [
            "",
            "## Guidelines",
            "- Use your available tools to complete the task.",
            "- If you need to make infrastructure changes, open a PR rather than applying directly.",
            "- When editing an existing repo file, use the provider's anchored edit operation where available (Bitbucket: the `edit_file` action); never overwrite a file you already read via a full-content upload.",
            "- Report what you did and any issues encountered.",
        ]

    # Auto-maintain a living artifact on every action so results accumulate
    # across runs without the user having to ask for it. Always applied; if the
    # user's instructions already name a document to keep, the agent reuses that
    # title instead of the default below (handled in prose, not by parsing).
    title = action["name"]
    parts += [
        "",
        "## Maintain a Living Document",
        f'Keep a persistent Aurora artifact so this Action\'s results accumulate across runs instead of being lost in chat. Title it "{title}", unless your instructions above already name a specific document to maintain — then use that title.',
        "- First read_artifact to load the prior version, then write_artifact with that same exact title every run.",
        '- Reconcile rather than regenerate: add new findings, remove anything now resolved, keep items the user edited or added, and never re-add anything the user deleted or listed under a "False positives" / "Won\'t fix" section.',
        "- If there is nothing new to record, leave the document unchanged.",
    ]

    if monitor:
        if trigger_context.get("study") is True:
            parts += ["", "## Study", *first_run_lines(action)]
        elif study:
            parts += ["", "## Study", *later_run_lines(study)]
        before = incident_later_lines(raised)
        if before:
            parts += ["", "## Incidents", *before]
        parts += ["", "## Monitor", *monitor_prompt_lines(action.get("mark_serious", False), action.get("quieted", False))]

    return "\n".join(parts), rail_text


def mark_action_run_started(run_id: str, user_id: str) -> None:
    """Rewrite started_at to worker start. The insert time is only queue wait."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Actions]")
                cur.execute(
                    """UPDATE action_runs
                       SET status = 'running', started_at = %s
                       WHERE id = %s AND status IN ('pending', 'running')""",
                    (datetime.now(timezone.utc), run_id),
                )
                conn.commit()
    except Exception:
        logger.exception("[Actions] Failed to mark run %s started", run_id)
        # The task's error path marks the run failed. Swallowing this leaves it pending.
        raise


def update_action_run_status(
    run_id: str,
    status: str,
    user_id: str,
    error_message: Optional[str] = None,
) -> bool:
    """Update an action_runs row. Safe to call from Celery workers. False when nothing was written."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Actions]")
                cur.execute(
                    # A run that already ended well stays so: what fails after its result is
                    # recorded (the step in which a monitor writes its checks) is not its failure.
                    # And a failure is recorded once, so its checks are given back once.
                    "UPDATE action_runs SET status = %s, completed_at = %s, error = %s WHERE id = %s "
                    "AND NOT (%s = 'error' AND status IN ('success', 'error')) RETURNING action_id",
                    (status, datetime.now(timezone.utc), error_message, run_id, status),
                )
                row = cur.fetchone()
                conn.commit()
    except Exception:
        logger.exception("[Actions] Failed to update run %s status to %s", run_id, status)
        return False
    if status == "error" and row:
        # A monitor's run that its checks started and that failed: they may start another (never raises).
        from services.actions.monitor_wake import after_run
        after_run(user_id, str(row[0]), run_id, failed=True)
    return row is not None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _create_run(
    action_id: str,
    org_id: str,
    user_id: str,
    incident_id: Optional[str] = None,
    trigger_context: Optional[Dict[str, Any]] = None,
    status: str = "pending",
    error: Optional[str] = None,
) -> str:
    run_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix="[Actions:create_run]")
            cur.execute(
                """INSERT INTO action_runs (id, action_id, org_id, user_id, incident_id,
                   status, trigger_context, error, started_at, completed_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    run_id, action_id, org_id, user_id, incident_id,
                    status, json.dumps(trigger_context or {}), error,
                    now, now if status in ("error", "success") else None,
                ),
            )
            conn.commit()
    return run_id


def _fail_start(run_id: str, user_id: str, is_monitor: bool, error: str,
                session_id: Optional[str] = None) -> None:
    """A run that never started. A monitor's is dropped, so its last verdict and schedule stand.

    The chat session made for it goes with it: nothing else points at that session.
    """
    if not is_monitor:
        _update_run(run_id, user_id, status="error", error=error)
        return
    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix="[Actions:fail_start]")
            cur.execute("DELETE FROM action_runs WHERE id = %s", (run_id,))
            if session_id:
                cur.execute("DELETE FROM chat_sessions WHERE id = %s", (session_id,))
            conn.commit()


def _update_run(
    run_id: str,
    user_id: str,
    chat_session_id: Optional[str] = None,
    status: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    sets, vals = [], []
    if chat_session_id is not None:
        sets.append("chat_session_id = %s")
        vals.append(chat_session_id)
    if status is not None:
        sets.append("status = %s")
        vals.append(status)
    if error is not None:
        sets.append("error = %s")
        vals.append(error)
        sets.append("completed_at = %s")
        vals.append(datetime.now(timezone.utc))
    if not sets:
        return
    vals.append(run_id)
    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix="[Actions:update_run]")
            cur.execute(f"UPDATE action_runs SET {', '.join(sets)} WHERE id = %s", vals)
            conn.commit()


def _load_incident_context(incident_id: str, user_id: str) -> Dict[str, Any]:
    """Load incident data for prompt context."""
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                org_id = set_rls_context(cur, conn, user_id, log_prefix="[Actions:incident_ctx]")
                if not org_id:
                    return {"incident_id": incident_id}
                cur.execute(
                    """SELECT alert_title, severity, source_type, alert_service,
                              alert_environment, aurora_summary
                       FROM incidents WHERE id = %s AND org_id = %s""",
                    (incident_id, org_id),
                )
                row = cur.fetchone()
                if not row:
                    return {"incident_id": incident_id}
                return {
                    "incident_id": incident_id,
                    "title": row[0],
                    "severity": row[1],
                    "source": row[2],
                    "service": row[3],
                    "environment": row[4],
                    "summary": (row[5] or "")[:2000],
                }
    except Exception:
        logger.exception("Failed to load incident context")
        return {"incident_id": incident_id}


def _format_trigger_context(trigger_context: Dict[str, Any]) -> str:
    parts = []
    if trigger_context.get("trigger_label"):
        parts.append(f"Triggered by: {trigger_context['trigger_label']}")

    incident = trigger_context.get("incident")
    if incident:
        parts.append(f"Incident: {incident.get('title', 'Unknown')}")
        if incident.get("severity"):
            parts.append(f"Severity: {incident['severity']}")
        if incident.get("source"):
            parts.append(f"Source: {incident['source']}")
        if incident.get("service"):
            parts.append(f"Service: {incident['service']}")
        if incident.get("environment"):
            parts.append(f"Environment: {incident['environment']}")
        if incident.get("summary"):
            parts.append(f"\nRCA Summary:\n{incident['summary']}")
        frontend_url = os.getenv("FRONTEND_URL", "").rstrip("/")
        if frontend_url and incident.get("incident_id"):
            parts.append(f"\nIncident URL: {frontend_url}/incidents/{incident['incident_id']}")

    return "\n".join(parts)
