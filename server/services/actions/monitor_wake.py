"""The wake: after a heartbeat, start the monitor's run early (DEV-1880, step 3).

A check that is off, and is not in seen, starts the monitor's ordinary run. The
run is told nothing about checks: its trigger context carries the lists to its
row, and the prompt prints none of it. Once the run has started, every check
that is off is added to seen, so a check that stays off starts no further run
until it has read healthy.

While the monitor has an incident open, a heartbeat in which a check in seen
reads healthy again starts one more run, so its OK can close the incident
without waiting for the timer. Its PROBLEM keeps the incident open.

A run that cannot start (a run is waiting or going, the owner is at the
background-run cap, or checks already started 6 runs of it in a day) leaves
seen as it was: the next heartbeat tries again. A recovery run also waits while
the owner has used half that cap: no failure waits on it.

A check that could not run starts nothing the first time. Twice in a row, it
counts as off: what it reads may be down or gone, so the monitor's run looks
before a fixer (services/actions/monitor_fixer.py) does. When every check
on one connection has not reached it twice in a row, the connection is lost:
the run is started once for it, the person who connected Slack is told once
(services/detection/access.py), and its checks wait until one of them runs again.
A check whose laptop is closed is skipped: it counts for nothing.

Strikes (step 4): when a run the checks started ends OK, each check that was
off gets a strike; PROBLEM or UNSURE clears them. A check with 2 strikes in a
row is paused until the checks are written again: it still runs and is
recorded, but starts nothing. A lost connection gives no strike, and neither
does a recovery run, which carries no off list. After an OK, a fixer
run looks at the checks that were off. When it finds one was right, the
monitor is run once more on the main model (look_again).
"""
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from services.actions.monitor_verdict import verdict_from_messages
from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorWake]"

SOURCE = "checks"
# The source of the run a fixer asks for when it finds a check was right.
SECOND_LOOK = "second_look"
MAX_RUNS_PER_DAY = 6
PAUSE_AT = 2
# A check that could not run this many heartbeats in a row is broken, not unlucky.
BROKEN_AT = 2
# The answer of a check that was not run because its laptop is closed.
SKIPPED = "skipped"

OFF, RECOVERED = "off", "recovered"


@dataclass
class Decision:
    """What one heartbeat asks for. kind None: start nothing."""
    kind: Optional[str]
    off: List[str] = field(default_factory=list)
    # The connections this heartbeat found lost.
    lost: List[str] = field(default_factory=list)
    recovered: List[str] = field(default_factory=list)
    seen_if_started: List[str] = field(default_factory=list)
    seen_otherwise: List[str] = field(default_factory=list)
    # What each check that was off read, for the fixer. The monitor's prompt prints none of it.
    read: Dict[str, str] = field(default_factory=dict)
    # When the checks were saved: strikes go only to the list the run was started from.
    saved: str = ""

    def trigger_context(self) -> Dict[str, Any]:
        if self.kind == RECOVERED:
            return {"source": SOURCE, "recovered": self.recovered}
        return {"source": SOURCE, "off": self.off, "lost": self.lost, "read": self.read, "saved": self.saved}


def _unique(names: List[str]) -> List[str]:
    return list(dict.fromkeys(names))


def paused(strikes: Any) -> Set[str]:
    """The checks that started runs for nothing twice in a row."""
    if not isinstance(strikes, dict):
        return set()
    return {n for n, c in strikes.items() if isinstance(c, int) and c >= PAUSE_AT}


def connection(check: Dict[str, Any]) -> str:
    """What a check reads through: its provider and target, an MCP server, or its tool's connector."""
    tool = check.get("tool")
    if not tool:
        return " ".join(part for part in (check.get("provider"), check.get("target")) if part)
    from services.detection.tool_check import MCP_TOOL
    if tool == MCP_TOOL:
        return "mcp:%s" % (check.get("args") or {}).get("server", "")
    try:
        from chat.backend.agent.skills.registry import SkillRegistry
        skills = SkillRegistry.get_instance()._skills
        return next((str(skill) for skill, meta in skills.items() if tool in (meta.tools or [])), tool)
    except Exception:
        return tool


def provider_of(connection_name: str) -> str:
    """The connection as the lost-access notice names it."""
    return connection_name.split(" ", 1)[0][:24]


def notice_key(connection_name: str) -> str:
    """What a monitor's lost-access notice is kept under (detection_access_alerts.provider, 32 characters).

    Apart from the older checks' notice for the same provider: theirs is closed when one
    of their checks runs again, which says nothing about what a monitor reads. One per
    connection, target included, so two clusters of one provider do not share a notice.
    """
    return "monitor:" + hashlib.sha256(connection_name.encode("utf-8")).hexdigest()[:24]


def triage(checks: List[Dict[str, Any]], answers: List[Dict[str, Any]],
           errors: Any, lost_before: Any = ()) -> Tuple[Dict[str, int], List[str], List[str]]:
    """(the count of each check that cannot run, the connections that are lost, the checks that are broken). Pure.

    The count is heartbeats in a row; a skipped check keeps its own. A
    connection is lost when every check on it has not reached it BROKEN_AT
    heartbeats in a row. A broken check could not run that many in a row on a
    connection that is not lost.
    """
    before = errors if isinstance(errors, dict) else {}
    count: Dict[str, int] = {}
    for answer in answers:
        name, had = answer["name"], before.get(answer["name"])
        had = had if isinstance(had, int) else 0
        if answer["status"] == STATUS_ERROR:
            count[name] = had + 1
        elif answer["status"] == SKIPPED and had:
            count[name] = had
    where = {check.get("name"): connection(check) for check in checks}
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for answer in answers:
        if answer["status"] != SKIPPED:
            groups.setdefault(where.get(answer["name"], ""), []).append(answer)

    def unreached(answer: Dict[str, Any]) -> bool:
        return (answer["status"] == STATUS_ERROR and not answer.get("reached")
                and count[answer["name"]] >= BROKEN_AT)

    lost = [name for name, group in groups.items() if all(unreached(a) for a in group)]
    # One whose checks were all skipped has shown nothing new: it stays as it was.
    lost += [name for name in lost_before if name not in groups and name in where.values()]
    broken = [a["name"] for a in answers if a["status"] == STATUS_ERROR
              and count[a["name"]] >= BROKEN_AT and where.get(a["name"], "") not in lost]
    return count, lost, broken


def wake_decision(answers: List[Dict[str, Any]], seen: List[str],
                  incident_open: Callable[[], bool], paused_names: Optional[Set[str]] = None,
                  lost: Optional[List[str]] = None, broken: Optional[List[str]] = None) -> Decision:
    """Decide from one heartbeat's answers and the seen list. Pure, but for *incident_open*.

    A paused check is left out, as if it were not in the list. *lost*: the
    connections found lost by this heartbeat, which start one run. *broken*: the
    checks that could not run twice in a row, which count as off: what they read may be gone.
    """
    answers = [a for a in answers if a["name"] not in (paused_names or set())]
    names = {a["name"] for a in answers}
    healthy = {a["name"] for a in answers if a["status"] == STATUS_PASS}
    off = [a["name"] for a in answers if a["status"] == STATUS_FAIL or a["name"] in (broken or ())]
    # A check no longer in the list is forgotten.
    seen = [n for n in _unique(seen) if n in names]
    still_seen = [n for n in seen if n not in healthy]

    if lost or any(n not in seen for n in off):
        read = {a["name"]: str(a.get("observed") or a.get("detail") or "")[:200]
                for a in answers if a["name"] in off}
        return Decision(OFF, off=off, lost=list(lost or []), read=read,
                        # Not started: a check that recovered meanwhile is kept, so the next heartbeat
                        # can still ask for its recovery run.
                        seen_if_started=_unique(still_seen + off), seen_otherwise=seen)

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
          AND (trigger_context ? 'recovered') = %s
          AND started_at > CURRENT_TIMESTAMP - INTERVAL '24 hours')
"""


def why_not(cur, org_id: str, action_id: str, user_id: str, kind: Optional[str] = OFF) -> str:
    """Why a run cannot be started now, or ''. The monitor being on is checked by the heartbeat."""
    # Recovery runs are counted apart, so a check that goes off and recovers does not use up
    # the runs the next failure needs.
    cur.execute(_GATE_SQL, (action_id, org_id, action_id, org_id, SOURCE, kind == RECOVERED))
    going, today = cur.fetchone()
    if going:
        return "a run is waiting or going"
    if today >= MAX_RUNS_PER_DAY:
        return "checks started %d %sruns in 24 hours" % (today, "recovery " if kind == RECOVERED else "")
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


def look_again(user_id: str, action_id: str) -> str:
    """Start the run a fixer asked for when it found a check was right. Its run id, or ''. Never raises.

    The monitor's ordinary run on the main model, told nothing about the check. It waits for
    a run that is going and for spare room: the heartbeat asks again until it has started.
    """
    from services.actions import monitor_checks
    from services.actions.executor import dispatch_action
    try:
        if not monitor_checks.enabled():
            return ""
        with monitor_checks._org_cursor(user_id, "look again") as (cur, conn, org_id):
            cur.execute(_GATE_SQL, (action_id, org_id, action_id, org_id, SOURCE, False))
            if (cur.fetchone()[0] or not has_spare_room(user_id)
                    or not monitor_checks.is_on(monitor_checks.load_action(cur, org_id, action_id))):
                return ""
            cur.execute(_OWED_SQL % "", (False, action_id, org_id, True))
            owed = cur.fetchone()
            conn.commit()
        if not owed:
            return ""
        run_id = ""
        try:
            run_id = dispatch_action(action_id=action_id, user_id=user_id, trigger_context={"source": SECOND_LOOK})
        finally:
            if not run_id:
                # Owed still, unless the checks were written again meanwhile.
                with monitor_checks._org_cursor(user_id, "look again later") as (cur, conn, org_id):
                    cur.execute(_OWED_SQL % "AND updated_at = %s ", (True, action_id, org_id, False, owed[0]))
                    conn.commit()
        logger.info("%s Monitor %s: run %s looks again after its fixer", _LOG, sanitize(action_id), sanitize(run_id))
        return run_id
    except Exception:
        logger.exception("%s Could not start the second look of monitor %s", _LOG, sanitize(action_id))
        return ""


_OWED_SQL = ("UPDATE monitor_checks SET look_again = %%s WHERE action_id = %%s AND org_id = %%s "
             "AND look_again = %%s %sRETURNING updated_at")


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


def _run_started_by_checks(cur, org_id: str, action_id: str, run_id: str):
    """(off, lost, saved, read, verdict, summary) of a run that checks started for a failure, else None."""
    from services.actions.monitor_checks import parse_json
    cur.execute(_RUN_SQL, (run_id, action_id, org_id))
    row = cur.fetchone()
    context = parse_json(row[0]) if row else None
    if not isinstance(context, dict) or context.get("source") != SOURCE:
        return None
    off, lost = ([n for n in context.get(key) or [] if isinstance(n, str)] for key in ("off", "lost"))
    saved = context.get("saved")
    if not (off or lost) or not isinstance(saved, str) or not saved:
        return None
    return (off, lost, saved, context.get("read"), *verdict_from_messages(parse_json(row[1])))


def _settle(cur, org_id: str, action_id: str, run, failed: bool):
    """Write what the run's end means for its checks. (strikes, verdict), or None when the list was written again."""
    from services.actions import monitor_fixer
    from services.actions.monitor_checks import parse_json
    off, lost, saved, read, verdict, summary = run
    if failed:
        verdict = None
    cur.execute(
        "SELECT commands, strikes, to_fix, seen, lost FROM monitor_checks "
        "WHERE action_id = %s AND org_id = %s AND state = 'ready' AND updated_at = %s::timestamptz "
        "FOR UPDATE",
        (action_id, org_id, saved),
    )
    row = cur.fetchone()
    if not row:
        return None
    commands, strikes, to_fix, seen, lost_now = (parse_json(value) for value in row)
    names = {c.get("name") for c in commands or [] if isinstance(c, dict)}
    strikes = struck(strikes, off, verdict, names)
    if verdict == "ok":
        # Each went off when nothing was wrong: a fixer looks at them together.
        to_fix = monitor_fixer.went_off(to_fix, [n for n in off if n in names], read, summary)
    elif verdict is None:
        # The run failed or gave no verdict, so nothing has looked: the next heartbeat may
        # start another. The 6 runs a day stop it from going round.
        seen = [n for n in seen or [] if n not in off]
        lost_now = [n for n in lost_now or [] if n not in lost]
    cur.execute(
        "UPDATE monitor_checks SET strikes = %s::jsonb, to_fix = %s::jsonb, seen = %s::jsonb, lost = %s::jsonb "
        "WHERE action_id = %s AND org_id = %s",
        (json.dumps(strikes), json.dumps(to_fix or {}), json.dumps(seen or []), json.dumps(lost_now or []),
         action_id, org_id),
    )
    return strikes, verdict


def after_run(user_id: str, action_id: str, run_id: str, failed: bool = False) -> Optional[Dict[str, int]]:
    """A monitor run ended: settle the checks that started it. Never raises.

    An OK gives them a strike and has a fixer look at them; a PROBLEM or UNSURE clears their
    strikes. A run that failed (*failed*) or gave no verdict takes them out of seen, so the
    next heartbeat starts another. Returns the strikes saved, or None when the run was not
    started by checks for a failure, or the checks were written again since.
    """
    from services.actions import monitor_fixer
    from services.actions.monitor_checks import enabled
    if not enabled() or not action_id or not run_id:
        return None
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix="%s:strikes" % _LOG)
            run = _run_started_by_checks(cur, org_id, action_id, run_id) if org_id else None
            settled = _settle(cur, org_id, action_id, run, failed) if run else None
            conn.commit()
        if settled is None:
            return None
        strikes, verdict = settled
        logger.info("%s Monitor %s: run %s said %s; strikes %s", _LOG, sanitize(action_id),
                    sanitize(run_id), verdict or "nothing", sanitize(json.dumps(strikes)))
    except Exception:
        logger.exception("%s Could not count the strikes of run %s", _LOG, sanitize(run_id))
        return None
    if verdict == "ok":
        monitor_fixer.start_pending(user_id, action_id)  # never raises
    return strikes
