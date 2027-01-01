"""The heartbeat: each monitor's checks run every 15 minutes, with no model (DEV-1880, step 2).

Celery beat calls heartbeat_due every minute. It claims, per org, the monitors
whose checks are due and queues one heartbeat each on the detection queue. A
heartbeat runs the monitor's checks one after another in one terminal pod,
records that it ran, and starts the monitor's run when a check calls for it
(monitor_wake.py). It also says so once when a whole connection is lost, and
starts again what an earlier heartbeat could not: a fixer, and the run a fixer
asked for.

The claim is beat_at itself: it is set when the heartbeat is queued, so a
heartbeat that is lost (a worker killed, a full queue) is simply due again one
interval later, and two ticks never queue the same monitor twice.
"""
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from celery_config import celery_app
from services.actions import monitor_checks, monitor_fixer, monitor_wake
from services.detection import STATUS_ERROR, STATUS_FAIL, access
from utils.auth.connector_access import pin_run_access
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
        "SELECT study_mark, state, commands, updated_at FROM monitor_checks WHERE action_id = %s AND org_id = %s",
        (action_id, org_id),
    )
    row = cur.fetchone()
    checks = None if row is None else {"study_mark": row[0], "state": row[1], "commands": row[2] or [],
                                       "saved_at": row[3]}
    return action, checks


def _run(user_id: str, action_id: str, checks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Run each check once, one after another, in one pod. [{name, status, observed, detail, reached}].

    A check whose laptop is closed is skipped. reached: an error came from what the check reads,
    not from Aurora's way to it.
    """
    from services.detection.execution import judge, release_pod

    answers = []
    pod = beat_pod_id(action_id)
    try:
        for check in checks:
            try:
                verdict = judge(check, user_id, pod, timeout=monitor_checks.CHECK_TIMEOUT_SECONDS, keep_pod=True)
                # Nothing was sent to a laptop that is closed or busy: the check says nothing this time.
                status = monitor_wake.SKIPPED if verdict.offline or verdict.deferred else verdict.status
                observed, detail, reached = verdict.observed or "", verdict.detail or "", verdict.ran
                # What a check read is kept in the run's row and may reach the fixer's model.
                observed = redact_tool_output("monitor_check", observed, user_id, pod)
                detail = redact_tool_output("monitor_check", detail, user_id, pod)
            except Exception as exc:
                # judge keeps its own errors; this is one it did not expect. Only this check is lost.
                logger.exception("%s A check of monitor %s raised", _LOG, sanitize(action_id))
                status, observed, detail, reached = STATUS_ERROR, "", type(exc).__name__, False
            answers.append({"name": check.get("name", ""), "status": status,
                            "observed": observed[:200], "detail": detail[:200], "reached": reached})
    finally:
        release_pod(user_id, pod)
    return answers


def _record(cur, org_id: str, action_id: str, mark: str, saved_at):
    """Lock the row for this heartbeat's answers. Its (seen, strikes, errors, lost, to_fix, look_again,
    whether its fixer died), or None when it is gone or changed.

    Changed includes a fixer's replacement saved while the checks ran: these
    answers are the old list's. Gone includes a monitor paused, or its sentence
    edited, while they ran: locked and read again, so neither can happen under this.
    """
    action = monitor_checks.load_action(cur, org_id, action_id, lock=True)
    if not monitor_checks.is_on(action) or monitor_checks.study_mark(action) != mark:
        return None
    cur.execute(
        "SELECT seen, strikes, errors, lost, to_fix, look_again, " + monitor_fixer.DIED_SQL + """ FROM monitor_checks
           WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s AND updated_at = %s
           FOR UPDATE""",
        (action_id, org_id, mark, monitor_checks.STATE_READY, saved_at),
    )
    row = cur.fetchone()
    return None if row is None else [monitor_checks.parse_json(value) for value in row]


def _tell_lost(user_id: str, org_id: str, checks: List[Dict[str, Any]], answers: List[Dict[str, Any]],
               lost: List[str], back: List[str]) -> None:
    """Say once per outage that a connection is lost, and close the notice of one that is back. Never raises.

    The notice is the old checks' (services/detection/access.py): one per org and provider,
    to whoever connected Slack, however many monitors lose it.
    """
    if not lost and not back:
        return
    try:
        where = {check.get("name"): monitor_wake.connection(check) for check in checks}
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
                return
            for name in back:
                access.resolve(cur, org_id, monitor_wake.notice_key(name))
            conn.commit()
            for name in lost:
                said = [a["detail"] for a in answers if where.get(a["name"]) == name]
                access.announce(cur, conn, user_id, org_id, monitor_wake.provider_of(name), len(said), said[0],
                                key=monitor_wake.notice_key(name))
    except Exception:
        logger.exception("%s Could not send the notice of a lost connection", _LOG)


def _decide(cur, user_id: str, org_id: str, action_id: str, saved_at, row, checks, answers):
    """Save what this heartbeat learned and decide on a run, under the row's lock.

    Returns (decision, why no run may start, the row's new state). Under the lock, so neither
    a run that ends nor a fixer that starts is written over. When a run is to start, seen
    and the connections found lost are written as they will be once it has: before the run
    exists, so a run that fails at once finds them there to take back (_not_started undoes
    them when the run does not start).
    """
    seen, strikes, errors, lost_before, to_fix, _owed, died = row
    lost_before = [name for name in lost_before or [] if isinstance(name, str)]
    errors, lost, broken = monitor_wake.triage(checks, answers, errors, lost_before)
    # A broken check starts the monitor's run first. Its fixer comes after an OK (monitor_wake._settle).
    to_fix = monitor_fixer.queued(to_fix, answers, [], died)
    paused = monitor_wake.paused(strikes)
    decision = monitor_wake.wake_decision(
        answers, list(seen or []),
        lambda: monitor_wake.incident_is_open(user_id, action_id),
        paused, [name for name in lost if name not in lost_before], broken,
    )
    decision.saved = saved_at.isoformat()
    why = monitor_wake.why_not(cur, org_id, action_id, user_id, decision.kind) if decision.kind else ""
    starting = bool(decision.kind and not why)
    kept = [n for n in lost if n in lost_before]
    cur.execute(
        "UPDATE monitor_checks SET errors = %s::jsonb, to_fix = %s::jsonb, lost = %s::jsonb, seen = %s::jsonb "
        "WHERE action_id = %s AND org_id = %s",
        (json.dumps(errors), json.dumps(to_fix), json.dumps(kept + decision.lost if starting else kept),
         json.dumps(decision.seen_if_started if starting else decision.seen_otherwise), action_id, org_id),
    )
    back = [name for name in lost_before if name not in lost]
    return decision, why, {"lost": lost, "back": back, "to_fix": to_fix, "paused": paused, "kept": kept}


def _not_started(user_id: str, org_id: str, action_id: str, mark: str, saved_at, decision, kept: List[str]) -> None:
    """The run did not start: its checks and connections may start one on the next heartbeat."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            # Not over a list the writer saved meanwhile: its save starts seen afresh.
            cur.execute(
                "UPDATE monitor_checks SET seen = %s::jsonb, lost = %s::jsonb "
                "WHERE action_id = %s AND org_id = %s AND study_mark = %s AND updated_at = %s",
                (json.dumps(decision.seen_otherwise), json.dumps(kept), action_id, org_id, mark, saved_at),
            )
            conn.commit()


def _said(kind: str, run_id: str, why: str, now: Dict[str, Any]) -> str:
    """What a heartbeat did, for the log."""
    note = " (paused: %s)" % ", ".join(sorted(now["paused"])) if now["paused"] else ""
    note += " (lost: %s)" % ", ".join(now["lost"]) if now["lost"] else ""
    if not kind:
        return "no run" + note
    if run_id:
        return "started run %s (%s)%s" % (run_id, kind, note)
    return "run not started (%s): %s%s" % (kind, why or "start failed", note)


def _after(user_id: str, org_id: str, action_id: str, mark: str, saved_at,
           checks: List[Dict[str, Any]], answers: List[Dict[str, Any]]) -> str:
    """Record the heartbeat and start the monitor's run when it calls for one. What happened, for the log."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            return "no org"
        row = _record(cur, org_id, action_id, mark, saved_at)
        if row is None:
            # The monitor was paused or edited, or its list replaced, while the checks ran.
            conn.commit()
            return "monitor or list changed"
        decision, why, now = _decide(cur, user_id, org_id, action_id, saved_at, row, checks, answers)
        conn.commit()

    run_id = monitor_wake.start(action_id, user_id, decision) if decision.kind and not why else ""
    if decision.kind and not why and not run_id:
        _not_started(user_id, org_id, action_id, mark, saved_at, decision, now["kept"])

    _tell_lost(user_id, org_id, checks, answers, now["lost"], now["back"])
    if monitor_fixer.pending(now["to_fix"]):
        monitor_fixer.start_pending(user_id, action_id)  # never raises
    if row[5] and not run_id:
        monitor_wake.look_again(user_id, action_id)  # never raises

    return _said(decision.kind, run_id, why, now)


@celery_app.task(name="services.actions.monitor_heartbeat.beat")
def beat(action_id: str, org_id: str, user_id: str) -> int:
    """On the detection queue. How many checks ran: what they read stays out of the task result store."""
    return len(run_heartbeat(action_id, org_id, user_id))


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
            if not monitor_checks.is_on(action):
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
            checks, saved_at = row["commands"], row["saved_at"]
            conn.commit()  # no connection held while the commands run
    except Exception:
        logger.exception("%s Could not load monitor %s", _LOG, sanitize(action_id))
        return []

    started = time.monotonic()
    # As the monitor's own runs: the checks of one Aurora made use Aurora's access, not its owner's.
    with pin_run_access(user_id, {"source": monitor_checks.SOURCE, "action_id": action_id}):
        answers = _run(user_id, action_id, checks)
    seconds = time.monotonic() - started

    try:
        outcome = _after(user_id, org_id, action_id, mark, saved_at, checks, answers)
    except Exception:
        logger.exception("%s Could not record the heartbeat of monitor %s", _LOG, sanitize(action_id))
        outcome = "not recorded"

    off = [a["name"] for a in answers if a["status"] == STATUS_FAIL]
    not_run = [a["name"] for a in answers if a["status"] == STATUS_ERROR]
    logger.info("%s Monitor %s: %d checks in %.1fs, %d off %s, %d could not run %s; %s", _LOG,
                sanitize(action_id), len(answers), seconds, len(off), sanitize(", ".join(off)),
                len(not_run), sanitize(", ".join(not_run)), sanitize(outcome))
    return answers
