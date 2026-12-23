"""The fixer: a run that may rewrite or remove one check that woke its monitor for nothing (DEV-1880, step 4).

When a run that checks started ends OK, the first check in its off list was
off while the run found nothing wrong. A background run of its own is started
for that check. It is given the monitor's sentence, the check, what the check
read at the heartbeat and the run's verdict line, never the run's transcript,
so it judges the check on its own. It may replace the check, remove it, or
leave it. It changes no other check.

It is the writer's kind of run (source monitor_checks, read-only, the writer's
model and tools), marked with the name of the check it fixes, and it gets
fix_monitor_check in place of save_monitor_checks. The monitor's own run is
told nothing of it.

One fixer per monitor at a time, at most 3 per monitor in a day, and only while
the owner has used under half the background-run cap, so a failure elsewhere
finds the slots its runs need. A fixer that cannot start, or leaves the check,
changes nothing: the second strike still pauses the check.
"""
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from services.actions import monitor_checks, monitor_wake
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorFixer]"

FIX_TOOL = "fix_monitor_check"
MAX_FIXES_PER_DAY = 3
# A fixer whose worker died: after this long another may start.
_STALE_MINUTES = 60
_READ_CHARS = 200


def is_fixer(meta: Any) -> bool:
    """Whether a run's trigger metadata marks the fixer of a check."""
    return (isinstance(meta, dict) and meta.get("source") == monitor_checks.SOURCE
            and isinstance(meta.get("fix"), str) and bool(meta.get("fix")))


# --- the prompt ----------------------------------------------------------------------------------

_NUMBER_WORDS = {"lt": "less than", "lte": "at most", "gt": "more than", "gte": "at least",
                 "eq": "exactly", "ne": "anything but"}
_TEXT_WORDS = {"contains": "contains", "not_contains": "does not contain", "eq": "is exactly",
               "ne": "is anything but", "empty": "is empty", "not_empty": "is not empty"}


def _value(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value) if isinstance(value, str) else str(value)


def passes_when(assertion: Any) -> str:
    """The check's healthy answer, in words."""
    if not isinstance(assertion, dict):
        return "(unknown)"
    op, expect, value = assertion.get("op"), assertion.get("expect"), assertion.get("value")
    if expect in ("number", "lines") and op in _NUMBER_WORDS:
        what = "the output, read as a number," if expect == "number" else "the number of non-empty lines"
        return "%s is %s %s" % (what, _NUMBER_WORDS[op], _value(value))
    if expect == "text" and op in _TEXT_WORDS:
        words = _TEXT_WORDS[op]
        return "the output %s" % words if op in ("empty", "not_empty") else "the output %s %s" % (words, _value(value))
    return "the output %s %s %s" % (expect, op, _value(value))


def fixer_prompt(sentence: str, check: Dict[str, Any], read: str, verdict_line: str) -> str:
    return "\n".join([
        "You look after one check of an Aurora monitor.",
        "",
        "A monitor watches something for a person. Between its runs, Aurora runs a few",
        "read-only commands, its checks, every 15 minutes, with no model. When a check",
        "goes off, the monitor's run starts early and looks for itself.",
        "",
        "The person asked the monitor:",
        sentence.strip(),
        "",
        "This check went off:",
        "  name: %s" % check.get("name", ""),
        "  command: %s" % monitor_checks.describe(check),
        "  it passes when: %s" % passes_when(check.get("assertion")),
        "  it read: %s" % (read.strip() or "(nothing)"),
        "",
        "The monitor's run then looked and ended:",
        verdict_line.strip(),
        "",
        "So the check went off when the run found nothing wrong. Find out why: run its",
        "command yourself and look at what it returns, with read-only commands only.",
        "Then do one of these:",
        "- Save a corrected check with fix_monitor_check, if another command or test",
        "  would go off when what the person asked about is wrong, and stay quiet",
        "  otherwise.",
        "- Remove it with fix_monitor_check and no check, if no check of this kind can",
        "  tell those apart.",
        "- Leave it, if you find the check was right and the run missed something.",
        "Change nothing else. End with one sentence saying what you did and why.",
    ])


# --- starting it ---------------------------------------------------------------------------------

_CLAIM_SQL = """
UPDATE monitor_checks
SET fixing = %s, fixing_at = NOW(),
    fixes = (SELECT COALESCE(jsonb_agg(t), '[]'::jsonb) FROM jsonb_array_elements_text(fixes) t
             WHERE t::timestamptz > NOW() - INTERVAL '24 hours') || jsonb_build_array(NOW())
WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s AND updated_at = %s::timestamptz
  AND (fixing IS NULL OR fixing_at < NOW() - %s * INTERVAL '1 minute')
  AND (SELECT COUNT(*) FROM jsonb_array_elements_text(fixes) t
       WHERE t::timestamptz > NOW() - INTERVAL '24 hours') < %s
RETURNING commands
"""

# Not started after all: give back the slot it took.
_UNCLAIM_SQL = """
UPDATE monitor_checks SET fixing = NULL, fixing_at = NULL, fixes = fixes - (jsonb_array_length(fixes) - 1)
WHERE action_id = %s AND org_id = %s AND fixing = %s
"""


def _first_off(context: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """(the run's first off check, the checks it was started under, what that check read), or None."""
    off = [n for n in context.get("off") or [] if isinstance(n, str) and n]
    saved = context.get("saved")
    if not off or not isinstance(saved, str) or not saved:
        return None
    readings = context.get("read") if isinstance(context.get("read"), dict) else {}
    read = readings.get(off[0])
    return off[0], saved, read if isinstance(read, str) else ""


def after_ok(user_id: str, action_id: str, context: Dict[str, Any], summary: Optional[str]) -> str:
    """A run that checks started ended OK: start the fixer of its first off check. Never raises.

    Returns the fixer's session id, or ''.
    """
    try:
        first = _first_off(context)
        if not monitor_checks.enabled() or first is None:
            return ""
        name, saved, read = first
        with monitor_checks._org_cursor(user_id, "fixer") as (cur, conn, org_id):
            action = monitor_checks.load_action(cur, org_id, action_id)
            if not action or not action.get("enabled") or not monitor_checks.is_monitor(action["trigger_config"]):
                return ""
            mark = monitor_checks.study_mark(action)
            cur.execute(_CLAIM_SQL, (name, action_id, org_id, mark, monitor_checks.STATE_READY, saved,
                                     _STALE_MINUTES, MAX_FIXES_PER_DAY))
            row = cur.fetchone()
            conn.commit()
        if not row:
            # Another fixer is going, 3 ran today, or the list changed since the run started.
            return ""
        check = next((c for c in monitor_checks.parse_json(row[0]) or [] if isinstance(c, dict) and c.get("name") == name), None)
        session_id = ""
        try:
            if check is not None:
                verdict_line = "VERDICT: OK %s" % (summary or "").strip()
                session_id = _start(user_id, org_id, action, mark, saved, check, read[:_READ_CHARS], verdict_line)
        finally:
            if not session_id:
                with monitor_checks._org_cursor(user_id, "unclaim fixer") as (cur, conn, org_id):
                    cur.execute(_UNCLAIM_SQL, (action_id, org_id, name))
                    conn.commit()
        if session_id:
            logger.info("%s Monitor %s: fixer %s started for check %s", _LOG, sanitize(action_id),
                        sanitize(session_id), sanitize(name))
        return session_id
    except Exception:
        logger.exception("%s Could not start the fixer of monitor %s", _LOG, sanitize(action_id))
        return ""


def _start(user_id: str, org_id: str, action: Dict[str, Any], mark: str, saved: str,
           check: Dict[str, Any], read: str, verdict_line: str) -> str:
    """Start the fixer. Its session id, or '' when it did not start."""
    # A fix can wait, since the run found nothing wrong: the next OK run tries again.
    if not monitor_wake.has_spare_room(user_id):
        return ""
    return monitor_checks.start_run(
        user_id, org_id, action, "Check fix", fixer_prompt(action["instructions"], check, read, verdict_line),
        {"study_mark": mark, "fix": check["name"], "saved": saved},
    )


# --- what the fixer saves ------------------------------------------------------------------------

def replace(user_id: str, action_id: str, mark: str, saved: str, name: str,
            new_check: Optional[Dict[str, Any]]) -> bool:
    """Put *new_check* in place of the check *name*, or remove it when None.

    False when the sentence or the list changed since the run that woke the
    monitor started. A replaced check starts with no strikes and is not seen.
    """
    with monitor_checks._org_cursor(user_id, "fix") as (cur, conn, org_id):
        action = monitor_checks.load_action(cur, org_id, action_id)
        if action is None or monitor_checks.study_mark(action) != mark:
            return False
        cur.execute(
            "SELECT commands, seen, strikes FROM monitor_checks "
            "WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s "
            "AND updated_at = %s::timestamptz FOR UPDATE",
            (action_id, org_id, mark, monitor_checks.STATE_READY, saved),
        )
        row = cur.fetchone()
        commands: List[Dict[str, Any]] = [c for c in (monitor_checks.parse_json(row[0]) if row else None) or [] if isinstance(c, dict)]
        if not any(c.get("name") == name for c in commands):
            conn.commit()
            return False
        if new_check is None:
            commands = [c for c in commands if c.get("name") != name]
        else:
            commands = [new_check if c.get("name") == name else c for c in commands]
        seen = [n for n in monitor_checks.parse_json(row[1]) or [] if n != name]
        strikes = {n: c for n, c in (monitor_checks.parse_json(row[2]) or {}).items() if n != name}
        cur.execute(
            """UPDATE monitor_checks
               SET commands = %s::jsonb, seen = %s::jsonb, strikes = %s::jsonb, state = %s,
                   updated_at = clock_timestamp()
               WHERE action_id = %s AND org_id = %s""",
            (json.dumps(commands), json.dumps(seen), json.dumps(strikes),
             monitor_checks.STATE_READY if commands else monitor_checks.STATE_NONE, action_id, org_id),
        )
        conn.commit()
    logger.info("%s Monitor %s: check %s %s", _LOG, sanitize(action_id), sanitize(name),
                "replaced" if new_check else "removed")
    return True


def fixer_finished(user_id: str, action_id: str, name: str) -> None:
    """A fixer ended: another may start. Never raises."""
    try:
        with monitor_checks._org_cursor(user_id, "fixer finished") as (cur, conn, org_id):
            cur.execute(
                "UPDATE monitor_checks SET fixing = NULL, fixing_at = NULL "
                "WHERE action_id = %s AND org_id = %s AND fixing = %s",
                (action_id, org_id, name),
            )
            conn.commit()
    except Exception:
        logger.exception("%s Could not record the end of the fixer of monitor %s", _LOG, sanitize(action_id))
