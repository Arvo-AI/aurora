"""The heartbeat: each monitor's checks run every 15 minutes, with no model (DEV-1880, step 2).

Celery beat calls heartbeat_due every minute. It claims, per org, the monitors
whose checks are due and queues one heartbeat each on the detection queue. A
heartbeat runs the monitor's checks one after another in one terminal pod,
records that it ran, and starts the monitor's run when a check calls for it
(monitor_wake.py).

The claim is beat_at itself: it is set when the heartbeat is queued, so a
heartbeat that is lost (a worker killed, a full queue) is simply due again one
interval later, and two ticks never queue the same monitor twice.
"""
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from celery_config import celery_app
from services.actions import monitor_checks, monitor_wake
from services.detection import STATUS_ERROR, STATUS_FAIL
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize
from utils.security.tool_output_redaction import redact_tool_output

logger = logging.getLogger(__name__)

_LOG = "[MonitorHeartbeat]"

# Per org per tick. The rest stay due and are taken on the next tick.
MAX_HEARTBEATS_PER_ORG_PER_TICK = 50


def beat_pod_id(action_id: str) -> str:
    """The pod a heartbeat runs in. Not the writer's: one releasing its pod must not end the other's."""
    return "monitor-beat-%s" % action_id


# --- finding the due monitors ------------------------------------------------------------------

_CLAIM_SQL = """
WITH due AS (
    SELECT m.action_id, a.created_by
    FROM monitor_checks m JOIN actions a ON a.id = m.action_id
    WHERE m.org_id = %s AND a.org_id = %s AND m.state = 'ready'
      AND a.enabled AND a.trigger_config->>'monitor' = 'true'
      AND (m.beat_at IS NULL OR m.beat_at <= NOW() - %s * INTERVAL '1 second')
    ORDER BY m.beat_at NULLS FIRST
    LIMIT %s
    FOR UPDATE OF m SKIP LOCKED
)
UPDATE monitor_checks m SET beat_at = NOW()
FROM due WHERE m.action_id = due.action_id
RETURNING m.action_id, due.created_by
"""


def claim_due(cur, org_id: str, interval: int, limit: int) -> List[Tuple[str, str]]:
    """Claim this org's due monitors: [(action_id, user to run as)].

    A monitor that is switched off, or no longer a monitor, is never due: its
    checks would run commands for nobody.
    """
    cur.execute(_CLAIM_SQL, (org_id, org_id, interval, limit))
    return [(str(action_id), created_by) for action_id, created_by in cur.fetchall()]


def _org_representatives() -> List[Tuple[str, str]]:
    """[(user_id, org_id)], one user per org. `users` is not RLS-protected."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (org_id) id, org_id FROM users WHERE org_id IS NOT NULL ORDER BY org_id, id"
        )
        return cur.fetchall()


@celery_app.task(name="services.actions.monitor_heartbeat.heartbeat_due")
def heartbeat_due() -> int:
    """Celery beat, every minute."""
    return queue_due()


def queue_due() -> int:
    """Queue one heartbeat for every monitor whose checks are due. Returns how many."""
    if not monitor_checks.enabled():
        return 0
    try:
        orgs = _org_representatives()
    except Exception:
        logger.exception("%s Could not list orgs", _LOG)
        return 0
    interval = monitor_checks.HEARTBEAT_SECONDS
    claimed: List[Tuple[str, str, str]] = []
    for user_id, org_id in orgs:
        try:
            with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
                if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
                    continue
                due = claim_due(cur, org_id, interval, MAX_HEARTBEATS_PER_ORG_PER_TICK)
                conn.commit()
            claimed.extend((action_id, org_id, owner) for action_id, owner in due)
        except Exception:
            logger.exception("%s Could not claim due monitors of org %s", _LOG, sanitize(org_id))
    for action_id, org_id, owner in claimed:
        try:
            beat.delay(action_id, org_id, owner)
        except Exception:
            # Its beat_at is set, so it is due again one interval later.
            logger.exception("%s Could not queue the heartbeat of monitor %s", _LOG, sanitize(action_id))
    return len(claimed)


# --- one heartbeat ---------------------------------------------------------------------------------

def _load(cur, org_id: str, action_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(the monitor, its checks row), either None when gone."""
    action = monitor_checks.load_action(cur, org_id, action_id)
    cur.execute(
        "SELECT study_mark, state, commands FROM monitor_checks WHERE action_id = %s AND org_id = %s",
        (action_id, org_id),
    )
    row = cur.fetchone()
    checks = None if row is None else {"study_mark": row[0], "state": row[1], "commands": row[2] or []}
    return action, checks


def _run(user_id: str, action_id: str, checks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Run each check once, one after another, in one pod. [{name, status, observed, detail}]."""
    from services.detection.execution import judge, release_pod

    answers = []
    pod = beat_pod_id(action_id)
    try:
        for check in checks:
            try:
                verdict = judge(check, user_id, pod, timeout=monitor_checks.CHECK_TIMEOUT_SECONDS, keep_pod=True)
                status, observed, detail = verdict.status, verdict.observed or "", verdict.detail or ""
                # What a check read is kept in the run's row and may reach the fixer's model.
                observed = redact_tool_output("monitor_check", observed, user_id, pod)
                detail = redact_tool_output("monitor_check", detail, user_id, pod)
            except Exception as exc:
                # judge keeps its own errors; this is one it did not expect. Only this check is lost.
                logger.exception("%s A check of monitor %s raised", _LOG, sanitize(action_id))
                status, observed, detail = STATUS_ERROR, "", type(exc).__name__
            answers.append({"name": check.get("name", ""), "status": status,
                            "observed": observed[:200], "detail": detail[:200]})
    finally:
        release_pod(user_id, pod)
    return answers


def _record(cur, org_id: str, action_id: str, mark: str):
    """Count the heartbeat. (seen, wake_at, updated_at, strikes) of the row, or None when it is gone or changed."""
    cur.execute(
        """UPDATE monitor_checks SET beats = beats + 1
           WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s
           RETURNING seen, wake_at, updated_at, strikes""",
        (action_id, org_id, mark, monitor_checks.STATE_READY),
    )
    return cur.fetchone()


def _after(user_id: str, org_id: str, action_id: str, mark: str, answers: List[Dict[str, Any]]) -> str:
    """Record the heartbeat and start the monitor's run when it calls for one. What happened, for the log."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            return "no org"
        row = _record(cur, org_id, action_id, mark)
        if row is None:
            # A writer replaced the list, or the sentence changed, while the checks ran.
            conn.commit()
            return "list changed"
        seen, wake_at, saved_at, strikes = row
        paused = monitor_wake.paused(strikes)
        decision = monitor_wake.wake_decision(
            answers, list(seen or []), wake_at,
            lambda: monitor_wake.incident_is_open(user_id, action_id),
            paused,
        )
        decision.saved = saved_at.isoformat()
        why = monitor_wake.why_not(cur, org_id, action_id, user_id, decision.kind) if decision.kind else ""
        conn.commit()

    run_id = monitor_wake.start(action_id, user_id, decision) if decision.kind and not why else ""
    seen_now = decision.seen_if_started if run_id else decision.seen_otherwise

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            # Not over a list the writer saved meanwhile: its save starts seen afresh.
            cur.execute(
                "UPDATE monitor_checks SET seen = %s::jsonb "
                "WHERE action_id = %s AND org_id = %s AND study_mark = %s AND updated_at = %s",
                (json.dumps(seen_now), action_id, org_id, mark, saved_at),
            )
            conn.commit()

    note = " (paused: %s)" % ", ".join(sorted(paused)) if paused else ""
    if not decision.kind:
        return "no run" + note
    if run_id:
        return "started run %s (%s)%s" % (run_id, decision.kind, note)
    return "run not started (%s): %s%s" % (decision.kind, why or "start failed", note)


@celery_app.task(name="services.actions.monitor_heartbeat.beat")
def beat(action_id: str, org_id: str, user_id: str) -> List[Dict[str, Any]]:
    """On the detection queue."""
    return run_heartbeat(action_id, org_id, user_id)


def run_heartbeat(action_id: str, org_id: str, user_id: str) -> List[Dict[str, Any]]:
    """One heartbeat of one monitor. Returns its answers (empty when nothing ran)."""
    # Checked again here: heartbeats queued before the switch was turned off must not run.
    if not monitor_checks.enabled():
        return []
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
                return []
            cur.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
            owner = cur.fetchone()
            if not owner or str(owner[0]) != str(org_id):
                # Credentials are resolved from the owner's current org: one who moved would
                # run this org's checks with another org's access (as detection's runner).
                logger.info("%s Monitor %s: its owner is no longer in its org", _LOG, sanitize(action_id))
                return []
            action, row = _load(cur, org_id, action_id)
            if row is None or row["state"] != monitor_checks.STATE_READY:
                return []
            if action is None or not action.get("enabled") or not monitor_checks.is_monitor(action["trigger_config"]):
                return []
            mark = row["study_mark"]
            if mark != monitor_checks.study_mark(action):
                # The sentence was edited: these checks were written for the old one.
                # Its next run studies the new sentence and writes new ones.
                cur.execute(
                    "DELETE FROM monitor_checks WHERE action_id = %s AND org_id = %s AND study_mark = %s",
                    (action_id, org_id, mark),
                )
                conn.commit()
                logger.info("%s Monitor %s was edited; its old checks are dropped", _LOG, sanitize(action_id))
                return []
            checks = row["commands"]
            conn.commit()  # no connection held while the commands run
    except Exception:
        logger.exception("%s Could not load monitor %s", _LOG, sanitize(action_id))
        return []

    started = time.monotonic()
    answers = _run(user_id, action_id, checks)
    seconds = time.monotonic() - started

    try:
        outcome = _after(user_id, org_id, action_id, mark, answers)
    except Exception:
        logger.exception("%s Could not record the heartbeat of monitor %s", _LOG, sanitize(action_id))
        outcome = "not recorded"

    off = [a["name"] for a in answers if a["status"] == STATUS_FAIL]
    not_run = [a["name"] for a in answers if a["status"] == STATUS_ERROR]
    logger.info("%s Monitor %s: %d checks in %.1fs, %d off %s, %d could not run %s; %s", _LOG,
                sanitize(action_id), len(answers), seconds, len(off), sanitize(", ".join(off)),
                len(not_run), sanitize(", ".join(not_run)), sanitize(outcome))
    return answers
