"""The wake: after a heartbeat, start the monitor's run early (DEV-1880, step 3).

A check that is off or could not run, and is not in seen, starts the monitor's
ordinary run. The run is told nothing about checks: its trigger context carries
the lists to its row, and the prompt prints none of it. Once the run has
started, every check that is off or could not run is added to seen, so a check
that stays off starts no further run until it has read healthy.

While the monitor has an incident open, a heartbeat in which a check in seen
reads healthy again starts one more run, so its OK can close the incident
without waiting for the timer. Its PROBLEM keeps the incident open.

A run that cannot start (a run is waiting or going, the owner is at the
background-run cap, or checks already started 6 runs of it in a day) leaves
seen as it was: the next heartbeat tries again. A recovery run also waits while
the owner has used half that cap: no failure waits on it.

Strikes (step 4): when a run the checks started ends OK, each check that was
off gets a strike; PROBLEM or UNSURE clears them. A check with 2 strikes in a
row is paused until the checks are written again: it still runs and is
recorded, but starts nothing. A check that could not run gets no strike, and
a recovery run, which carries no off list, gives none. After an OK, a fixer
run may correct the first check that was off (services/actions/monitor_fixer.py).
"""
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

from services.actions.monitor_verdict import verdict_from_messages
from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorWake]"

SOURCE = "checks"
MAX_RUNS_PER_DAY = 6
PAUSE_AT = 2

OFF, RECOVERED = "off", "recovered"


@dataclass
class Decision:
    """What one heartbeat asks for. kind None: start nothing."""
    kind: Optional[str]
    off: List[str] = field(default_factory=list)
    could_not_run: List[str] = field(default_factory=list)
    recovered: List[str] = field(default_factory=list)
    seen_if_started: List[str] = field(default_factory=list)
    seen_otherwise: List[str] = field(default_factory=list)
    # What each off check read, for the fixer. The monitor's prompt prints none of it.
    read: Dict[str, str] = field(default_factory=dict)
    # When the checks were saved: strikes go only to the list the run was started from.
    saved: str = ""

    def trigger_context(self) -> Dict[str, Any]:
        if self.kind == RECOVERED:
            return {"source": SOURCE, "recovered": self.recovered}
        return {"source": SOURCE, "off": self.off, "could_not_run": self.could_not_run,
                "read": self.read, "saved": self.saved}


def _unique(names: List[str]) -> List[str]:
    return list(dict.fromkeys(names))


def paused(strikes: Any) -> Set[str]:
    """The checks that started runs for nothing twice in a row."""
    if not isinstance(strikes, dict):
        return set()
    return {n for n, c in strikes.items() if isinstance(c, int) and c >= PAUSE_AT}


def wake_decision(answers: List[Dict[str, Any]], seen: List[str], wake_at: int,
                  incident_open: Callable[[], bool], paused_names: Optional[Set[str]] = None) -> Decision:
    """Decide from one heartbeat's answers and the seen list. Pure, but for *incident_open*.

    A paused check is left out, as if it were not in the list.
    """
    answers = [a for a in answers if a["name"] not in (paused_names or set())]
    names = {a["name"] for a in answers}
    healthy = {a["name"] for a in answers if a["status"] == STATUS_PASS}
    off = [a["name"] for a in answers if a["status"] == STATUS_FAIL]
    could_not_run = [a["name"] for a in answers if a["status"] == STATUS_ERROR]
    # A check no longer in the list is forgotten.
    seen = [n for n in _unique(seen) if n in names]
    still_seen = [n for n in seen if n not in healthy]

    new = [n for n in off + could_not_run if n not in seen]
    if new and len(new) >= max(1, wake_at or 1):
        read = {a["name"]: str(a.get("observed") or a.get("detail") or "")[:200]
                for a in answers if a["status"] == STATUS_FAIL}
        return Decision(OFF, off=off, could_not_run=could_not_run, read=read,
                        seen_if_started=_unique(still_seen + off + could_not_run), seen_otherwise=still_seen)

    recovered = [n for n in seen if n in healthy]
    if recovered and incident_open():
        # A check that went off reads healthy again. Not every one: a check that lingers (events
        # are kept for an hour) would hold the incident open until the timer. Kept until the run starts.
        return Decision(RECOVERED, recovered=recovered, seen_if_started=still_seen, seen_otherwise=seen)

    return Decision(None, seen_if_started=still_seen, seen_otherwise=still_seen)


# --- starting the run ------------------------------------------------------------------------------

_GATE_SQL = """
SELECT EXISTS (SELECT 1 FROM action_runs
               WHERE action_id = %s AND org_id = %s AND status IN ('pending', 'running')),
       (SELECT COUNT(*) FROM action_runs
        WHERE action_id = %s AND org_id = %s AND trigger_context->>'source' = %s
          AND started_at > CURRENT_TIMESTAMP - INTERVAL '24 hours')
"""


def why_not(cur, org_id: str, action_id: str, user_id: str, kind: Optional[str] = OFF) -> str:
    """Why a run cannot be started now, or ''. The monitor being on is checked by the heartbeat."""
    cur.execute(_GATE_SQL, (action_id, org_id, action_id, org_id, SOURCE))
    going, today = cur.fetchone()
    if going:
        return "a run is waiting or going"
    if today >= MAX_RUNS_PER_DAY:
        return "checks started %d runs in 24 hours" % today
    if kind == RECOVERED and not has_spare_room(user_id):
        # It only confirms a recovery, so it waits for a heartbeat when slots are plenty.
        return "its owner is near the background-run cap"
    if not _has_room(user_id):
        return "its owner is at the background-run cap"
    return ""


def _has_room(user_id: str, keep: int = 0) -> bool:
    """Whether the owner is under the background-run cap with keep slots to spare. Asking takes no slot."""
    from chat.background.task import has_background_chat_room
    return has_background_chat_room(user_id, keep)


def has_spare_room(user_id: str) -> bool:
    """Whether the owner has used under half the background-run cap.

    Runs that no failure waits on (a recovery, a check's fix) start only then, so a
    failure that wakes many monitors at once finds the slots its runs need.
    """
    from chat.intake_limit import background_chat_rate_limit_max
    return _has_room(user_id, background_chat_rate_limit_max() // 2)


def start(action_id: str, user_id: str, decision: Decision) -> str:
    """Start the monitor's run. Its run id, or '' when it did not start."""
    from services.actions.executor import dispatch_action
    try:
        return dispatch_action(action_id=action_id, user_id=user_id, trigger_context=decision.trigger_context())
    except Exception:
        # Rate limited since the gate, or a failed start: the next heartbeat tries again.
        logger.exception("%s Could not start the run of monitor %s", _LOG, sanitize(action_id))
        return ""


def incident_is_open(user_id: str, action_id: str) -> bool:
    from services.actions.monitor_incidents import raised
    return any(row.get("status") in ("investigating", "analyzed") for row in raised(user_id, action_id))


# --- strikes ---------------------------------------------------------------------------------------

def struck(strikes: Any, off: List[str], verdict: Optional[str], names: Set[str]) -> Dict[str, int]:
    """The strikes after a run started for *off* ended with *verdict*. Pure.

    OK: one more for each. PROBLEM or UNSURE: back to none. No verdict: unchanged.
    A check no longer in the list (*names*) is forgotten.
    """
    kept = {n: c for n, c in (strikes if isinstance(strikes, dict) else {}).items()
            if n in names and isinstance(c, int)}
    for name in _unique([n for n in off if n in names]):
        if verdict == "ok":
            kept[name] = kept.get(name, 0) + 1
        elif verdict in ("problem", "unsure"):
            kept.pop(name, None)
    return kept


_RUN_SQL = """
SELECT r.trigger_context, s.messages
FROM action_runs r LEFT JOIN chat_sessions s ON s.id = r.chat_session_id
WHERE r.id = %s AND r.action_id = %s AND r.org_id = %s
"""


def after_run(user_id: str, action_id: str, run_id: str) -> Optional[Dict[str, int]]:
    """A monitor run ended: give or clear the strikes of the checks that started it. Never raises.

    Returns the strikes saved, or None when the run was not started by checks that were off,
    or the checks were written again since. After an OK it may start a fixer.
    """
    from services.actions.monitor_checks import enabled, parse_json
    if not enabled() or not action_id or not run_id:
        return None
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix="%s:strikes" % _LOG)
            if not org_id:
                return None
            cur.execute(_RUN_SQL, (run_id, action_id, org_id))
            row = cur.fetchone()
            context = parse_json(row[0]) if row else None
            if not isinstance(context, dict) or context.get("source") != SOURCE:
                return None
            off = [n for n in context.get("off") or [] if isinstance(n, str)]
            saved = context.get("saved")
            if not off or not isinstance(saved, str) or not saved:
                return None
            verdict, summary = verdict_from_messages(parse_json(row[1]))
            cur.execute(
                "SELECT commands, strikes FROM monitor_checks "
                "WHERE action_id = %s AND org_id = %s AND state = 'ready' AND updated_at = %s::timestamptz "
                "FOR UPDATE",
                (action_id, org_id, saved),
            )
            checks = cur.fetchone()
            if not checks:
                conn.commit()
                return None
            names = {c.get("name") for c in (parse_json(checks[0]) or []) if isinstance(c, dict)}
            strikes = struck(parse_json(checks[1]), off, verdict, names)
            cur.execute(
                "UPDATE monitor_checks SET strikes = %s::jsonb WHERE action_id = %s AND org_id = %s",
                (json.dumps(strikes), action_id, org_id),
            )
            conn.commit()
        logger.info("%s Monitor %s: run %s said %s; strikes %s", _LOG, sanitize(action_id),
                    sanitize(run_id), verdict or "nothing", sanitize(json.dumps(strikes)))
    except Exception:
        logger.exception("%s Could not count the strikes of run %s", _LOG, sanitize(run_id))
        return None
    if verdict == "ok":
        # The check went off when nothing was wrong: a fixer may correct it (never raises).
        from services.actions.monitor_fixer import after_ok
        after_ok(user_id, action_id, context, summary)
    return strikes
