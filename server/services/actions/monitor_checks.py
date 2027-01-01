"""A monitor's checks: read-only commands and read tool calls Aurora runs with no model between the monitor's runs.

After a monitor has studied what it watches (monitor_study.py), its run writes
them itself: once its verdict is given and recorded, the same conversation gets
one more step, on the main model, in which it saves up to 25 checks, each with
the answer it gives while healthy (save_monitor_checks). It has just looked at
everything, so it does not look again. The step is called the writer below.

The checks decide when the monitor's run looks. They never decide what it
sees: a run is told about them only after its verdict, and the step changes
neither the verdict nor the run's row.

One row per monitor in monitor_checks. Its study_mark is the mark its study is
saved under, so a new sentence, which gets a new study, gets new checks:
    writing  a run was given the step for this study
    ready    it saved at least one check
    none     the step ended with none saved; the monitor runs on its schedule only
"""
import json
import logging
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from services.actions.monitor_study import saved_study, study_title
from services.actions.schedule import stored_interval
from services.actions.monitor_verdict import CHECKS_STEP, MONITOR_MODE, is_monitor, monitors_are_actions
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorChecks]"

SOURCE = "monitor_checks"
SAVE_TOOL = "save_monitor_checks"

STATE_WRITING, STATE_READY, STATE_NONE = "writing", "ready", "none"

# How often the checks run. A check that reads a span of time reads at least this much.
HEARTBEAT_SECONDS = 900
# How long one check may take, when it is saved and on every heartbeat.
CHECK_TIMEOUT_SECONDS = 15


def _env_count(name: str, default: int, most: int) -> int:
    """A whole number from 1 to *most* set by the install, or *default*."""
    try:
        return min(max(int(os.getenv(name) or default), 1), most)
    except ValueError:
        return default


# Per monitor. No more than a heartbeat can run one after another, each to its limit, before the next is due.
MAX_CHECKS = _env_count("MONITOR_CHECKS_MAX", 25, HEARTBEAT_SECONDS // CHECK_TIMEOUT_SECONDS - 10)
# Across all of an org's monitors (40 full ones): every heartbeat runs on the shared
# detection queue, so one org cannot fill it.
MAX_CHECKS_PER_ORG = _env_count("MONITOR_CHECKS_MAX_PER_ORG", 1000, 10000)
# The step is given at most twice for one study: once, and again if the first
# left its row writing for an hour (it failed, or its worker died).
MAX_TRIES = 2
_STUCK_MINUTES = 60

_MAX_NAME = 80
_MAX_TARGET = 255
_MAX_COMMAND = 4000  # as a detection check's
_TITLE_CHARS = 80


def enabled() -> bool:
    """MONITOR_CHECKS_ENABLED, on unless false. Off: no writer, no heartbeat, no wake."""
    switch = (os.getenv("MONITOR_CHECKS_ENABLED") or "true").strip().lower() != "false"
    return switch and monitors_are_actions()


def study_mark(action: Dict[str, Any]) -> str:
    """The mark this monitor's current study is saved under: the end of its study_title."""
    return study_title(action)[-8:]


def pod_id(action_id: str) -> str:
    """The check_id every check of one monitor runs under, so they share one terminal pod."""
    return "monitor-%s" % action_id


# --- the writer's prompt -------------------------------------------------------------------------

def writer_prompt(sentence: str, study: str) -> str:
    return "\n".join([
        CHECKS_STEP,
        "It is about what the person asked you to watch:",
        "",
        sentence.strip(),
        "",
        "----- study -----",
        study.strip(),
        "----- end of study -----",
        "",
        "Aurora studied this monitor when it was set up. The study is between the lines above.",
        "Write the commands Aurora will run by itself every 15 minutes, with no model, between the monitor's runs.",
        "They are the heartbeat of what the person asked about: when one of them is off, the monitor is run to look.",
        "",
        "Choose them across everything connected that bears on the person's sentence, not one system only:",
        "- Each is one read-only command that answers once and exits, with its output shaped to one",
        "  number or a short text, and the answer it gives while healthy.",
        "- Aim them at the ways this would fail that the study lists, the quiet ones included.",
        "  A failure that has already happened once is the first thing to have a command for.",
        "- A command reads whether the thing is working, not what shape it has today. One that would go",
        "  off on a normal deploy, restart or scale-up is a bad command.",
        "- Each way of failing gets a command that reads the thing itself, not only a sign that something",
        "  changed. What cannot be read that way, leave out.",
        "- The study's own checks are where to start. Use only commands you ran yourself in this run and saw work.",
        "- Ten to fifteen is typical. Fewer is right when fewer cover it.",
        "",
        "Save them with save_monitor_checks. It runs every command once. One that cannot run is refused.",
        "One that is off right now is reported back: correct its healthy answer, unless what it shows is a",
        "real problem. Calling it again replaces the whole list, so send the full corrected list.",
        "Change nothing, open no incident and give no new verdict: the one above stands.",
        "",
        # Not in the spec: checks were commands only when it was written.
        "A command can also be one call of a read tool you used in this run (Datadog, New Relic, Elastic,",
        "RabbitMQ, an incident platform, ...): give its tool, args and a path to the one value it reads.",
    ])


# --- what the writer sends ------------------------------------------------------------------------

def _clean(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _stripped(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _assertion(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """(the assertion, why it cannot be used or '')."""
    from services.detection.assertion import validation_error
    assertion = {"expect": raw.get("expect"), "op": raw.get("op"), "value": raw.get("value")}
    return assertion, validation_error(assertion)


def clean_command(raw: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(check, '') or (None, why it cannot be saved). Runs nothing.

    The command must be one the read-only classifier takes, answer once, and,
    when it reads a span of time, read at least the time between heartbeats.
    """
    from services.detection.store import command_problem

    name = _clean(raw.get("name"))
    if not name or len(name) > _MAX_NAME:
        return None, "name must be 1-%d characters" % _MAX_NAME
    if "<" in name or ">" in name:
        # Chat platforms read angle brackets as a mention.
        return None, "name must not contain '<' or '>'"
    if raw.get("tool"):
        return _clean_tool_check(name, raw)
    provider = _clean(raw.get("provider")).lower()
    if not provider:
        return None, "provider is required"
    target = _clean(raw.get("target"))
    if len(target) > _MAX_TARGET:
        return None, "target must be at most %d characters" % _MAX_TARGET
    command = _stripped(raw.get("command"))
    if not command:
        return None, "command is required"
    if len(command) > _MAX_COMMAND:
        return None, "command must be at most %d characters" % _MAX_COMMAND
    window_seconds = raw.get("window_seconds") or 0
    check = {"name": name, "provider": provider, "target": target, "command": command,
             "interval_seconds": HEARTBEAT_SECONDS}
    problem = command_problem(check, window_seconds, 0)
    if problem:
        return None, problem
    assertion, problem = _assertion(raw)
    if problem:
        return None, problem
    check.pop("interval_seconds")
    check.pop("lag_seconds", None)
    check["assertion"] = assertion
    return check, ""


def _clean_tool_check(name: str, raw: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """A check that calls a read tool: (check, '') or (None, why). Runs nothing."""
    from services.detection import tool_check

    if raw.get("command"):
        return None, "a check has a command or a tool, not both"
    if raw.get("window_seconds"):
        return None, "window_seconds is for a command: give a tool its span relative to now, in args"
    tool = _clean(raw.get("tool"))
    args = raw.get("args") if raw.get("args") is not None else {}
    path = _stripped(raw.get("path"))
    problem = tool_check.problem(tool, args, path)
    if problem:
        return None, problem
    assertion, problem = _assertion(raw)
    if problem:
        return None, problem
    return {"name": name, "tool": tool, "args": args, "path": path, "assertion": assertion}, ""


def describe(check: Dict[str, Any]) -> str:
    """What the check runs, as one line: its command, or the tool it calls."""
    if check.get("tool"):
        from services.detection.tool_check import describe as describe_tool
        return describe_tool(check)
    return str(check.get("command") or "")


def clean_commands(raw: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """(the checks that can be saved, [{name, why}] for the rest). Runs nothing."""
    kept: List[Dict[str, Any]] = []
    refused: List[Dict[str, str]] = []
    names = set()
    for item in raw:
        check, problem = clean_command(item if isinstance(item, dict) else {})
        label = (_clean(item.get("name")) if isinstance(item, dict) else "") or "(no name)"
        if check and check["name"].lower() in names:
            check, problem = None, "another check in this list has the same name"
        if check is None:
            refused.append({"name": label, "why": problem})
            continue
        names.add(check["name"].lower())
        kept.append(check)
    return kept, refused


# --- storage -------------------------------------------------------------------------------------

@contextmanager
def _org_cursor(user_id: str, what: str) -> Iterator[Tuple[Any, Any, str]]:
    """Yield (cursor, conn, org_id) with the user's org set for row security."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix="%s:%s" % (_LOG, what))
        if not org_id:
            raise ValueError("no_org")
        yield cur, conn, org_id


def parse_json(value: Any) -> Any:
    """A JSON column's value: as the driver gave it, parsed when it came as text, None when unreadable."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def load_action(cur, org_id: str, action_id: str, lock: bool = False) -> Optional[Dict[str, Any]]:
    """The action, or None. *lock*: it cannot be edited, paused or deleted until the caller commits."""
    cur.execute(
        "SELECT id, name, instructions, trigger_config, enabled, created_by FROM actions "
        "WHERE id = %s AND org_id = %s" + (" FOR SHARE" if lock else ""),
        (action_id, org_id),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {"id": str(row[0]), "name": row[1], "instructions": row[2] or "",
            "trigger_config": parse_json(row[3]), "enabled": row[4], "owner": str(row[5] or "")}


def is_on(action: Optional[Dict[str, Any]]) -> bool:
    """Whether the action is there, enabled, and a monitor that checks could start sooner.

    Not one that runs at least as often as its checks would.
    """
    if not (action and action["enabled"] and is_monitor(action["trigger_config"])):
        return False
    interval = stored_interval(action["trigger_config"].get("interval_seconds"))
    return interval is None or interval > HEARTBEAT_SECONDS


# The row is taken for a new writer when it is for another study, or when its writer
# has said nothing for an hour and has not been started twice already.
_CLAIM_SQL = """
    INSERT INTO monitor_checks (action_id, org_id, study_mark, state, tries)
    VALUES (%s, %s, %s, 'writing', 1)
    ON CONFLICT (action_id) DO UPDATE
    SET tries = CASE WHEN monitor_checks.study_mark = EXCLUDED.study_mark
                     THEN monitor_checks.tries + 1 ELSE 1 END,
        study_mark = EXCLUDED.study_mark, state = 'writing', commands = '[]'::jsonb,
        seen = '[]'::jsonb, strikes = '{}'::jsonb, errors = '{}'::jsonb, to_fix = '{}'::jsonb,
        lost = '[]'::jsonb, look_again = FALSE, fixing = NULL, fixing_at = NULL, beat_at = NULL,
        updated_at = NOW()
    WHERE monitor_checks.study_mark <> EXCLUDED.study_mark
       OR (monitor_checks.state = 'writing'
           AND monitor_checks.updated_at < NOW() - %s * INTERVAL '1 minute'
           AND monitor_checks.tries < %s)
    RETURNING tries
"""


def _claim(cur, org_id: str, action_id: str, mark: str) -> bool:
    """Take the row for a writer of this study. False when it has checks, or a writer, already."""
    cur.execute(_CLAIM_SQL, (action_id, org_id, mark, _STUCK_MINUTES, MAX_TRIES))
    return cur.fetchone() is not None


class OrgFull(Exception):
    """Saving would take the org past MAX_CHECKS_PER_ORG, or Aurora's own monitors past their share of it.
    *room*: how many it may still save here."""

    def __init__(self, room: int):
        super().__init__("org has room for %d checks" % room)
        self.room = room


_ORG_COUNT_SQL = """
SELECT COALESCE(SUM(jsonb_array_length(commands)), 0) FROM monitor_checks
WHERE org_id = %s AND state = %s AND action_id <> %s
"""


def _org_room(cur, org_id: str, action_id: str) -> int:
    """How many checks the org's other monitors leave for this one. One Aurora made also keeps to the share of those."""
    from services.actions import auto_monitors

    cur.execute(_ORG_COUNT_SQL, (org_id, STATE_READY, action_id))
    room = MAX_CHECKS_PER_ORG - int(cur.fetchone()[0])
    if auto_monitors.made_by_aurora(cur, org_id, action_id):
        room = min(room, auto_monitors.room_left(cur, org_id, action_id))
    return max(0, room)


def save(user_id: str, action_id: str, mark: str, checks: List[Dict[str, Any]]) -> bool:
    """Replace the monitor's checks with *checks*. False when its sentence was changed, or the monitor deleted, meanwhile.

    Raises OrgFull, saving nothing, when the org's other monitors leave too little room.
    """
    from services.actions import auto_monitors

    with _org_cursor(user_id, "save") as (cur, conn, org_id):
        # The row keeps the old mark until the monitor's next run, so ask the monitor itself.
        # Locked, so neither can change under this save: a pause that follows drops what it saved.
        action = load_action(cur, org_id, action_id, lock=True)
        if not is_on(action) or study_mark(action) != mark:
            conn.commit()
            return False
        # One save at a time per org, so two writers cannot both take the last room.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("monitor_checks:" + org_id,))
        room = _org_room(cur, org_id, action_id)
        if len(checks) > room:
            auto_monitors.note_no_room(cur, org_id, action_id, True)
            conn.commit()  # no list was written; this ends the lock
            raise OrgFull(room)
        saved = put_checks(cur, org_id, action_id, mark, checks)
        if saved:
            auto_monitors.note_no_room(cur, org_id, action_id, False)
        conn.commit()
    return saved


def put_checks(cur, org_id: str, action_id: str, mark: str, checks: List[Dict[str, Any]], beat_now: bool = False) -> bool:
    """Replace the list in the caller's transaction. False when the row is not of this study. *beat_now*: count now as
    its last heartbeat, so that the next is a whole beat away."""
    cur.execute(
        """UPDATE monitor_checks
           SET commands = %s::jsonb, state = %s, seen = '[]'::jsonb, strikes = '{}'::jsonb,
               errors = '{}'::jsonb, to_fix = '{}'::jsonb, lost = '[]'::jsonb, look_again = FALSE,
               fixing = NULL, fixing_at = NULL, updated_at = NOW()""" + (", beat_at = NOW()" if beat_now else "") + """
           WHERE action_id = %s AND org_id = %s AND study_mark = %s
           RETURNING 1""",
        (json.dumps(checks), STATE_READY, action_id, org_id, mark),
    )
    return cur.fetchone() is not None


_DROP_IF_OFF_SQL = """
DELETE FROM monitor_checks m USING actions a
WHERE m.action_id = %s AND a.id = m.action_id AND a.org_id = m.org_id
  AND NOT (a.enabled AND COALESCE(a.trigger_config->>'monitor', '') = 'true'
           AND NOT (a.trigger_config->>'interval_seconds' ~ '^[0-9]+$'
                    AND (a.trigger_config->>'interval_seconds')::numeric <= %s))
"""


def drop_if_off(cur, action_id: str) -> None:
    """Drop the checks of a monitor that is paused, is no longer a monitor, or now runs as often as they would.

    They would not run, and they would hold room under MAX_CHECKS_PER_ORG. Once it is
    on again, its next run writes new ones. The caller commits.
    """
    cur.execute(_DROP_IF_OFF_SQL, (action_id, HEARTBEAT_SECONDS))


def writer_finished(user_id: str, action_id: str, mark: str) -> None:
    """The step that writes the checks ended well. If it saved nothing, the monitor has none. Never raises.

    Unless the org had no room for any: then the row goes, and a run that finds room is given the step.
    """
    try:
        with _org_cursor(user_id, "finished") as (cur, conn, org_id):
            where = "WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s"
            row = (action_id, org_id, mark, STATE_WRITING)
            if _org_room(cur, org_id, action_id):
                cur.execute("UPDATE monitor_checks SET state = %s, updated_at = NOW() " + where, (STATE_NONE,) + row)
            else:
                cur.execute("DELETE FROM monitor_checks " + where, row)
            conn.commit()
    except Exception:
        logger.exception("%s Could not record the end of the writer of monitor %s", _LOG, sanitize(action_id))


# --- the fixer's run, and the step that writes the checks ----------------------------------------

def start_run(user_id: str, org_id: str, action: Dict[str, Any], title: str, prompt: str,
              meta: Dict[str, Any]) -> str:
    """Start a background run for *action* that is not a run of the monitor. Its session id, or '' at the owner's cap.

    The fixer is such a run: read-only, on the main model, and nothing is sent to anyone when it ends.
    """
    from chat.background.task import (
        create_background_chat_session,
        is_background_chat_allowed,
        run_background_chat,
    )

    if not is_background_chat_allowed(user_id):
        return ""
    meta = dict(meta, source=SOURCE, action_id=action["id"])
    session_id = create_background_chat_session(
        user_id=user_id, title="%s: %s" % (title, action["name"][:_TITLE_CHARS]),
        trigger_metadata=meta, org_id=org_id,
    )
    run_background_chat.delay(
        user_id=user_id, session_id=session_id, initial_message=prompt,
        trigger_metadata=meta, mode=MONITOR_MODE, send_notifications=False,
        # The only part a person wrote: what the input rail should look at.
        rail_text=action["instructions"],
    )
    return session_id


def after_monitor_run(user_id: str, action_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """A monitor run ended with success: (the step's prompt, its trigger metadata) when it is to write
    the checks of its study, else None. Never raises.

    So a new monitor gets checks at the end of its study, one that already exists at the end
    of its next run, and an edited sentence new ones after its new study. The row is taken
    here: the caller runs the step and calls writer_finished when it ended well. One that
    failed leaves its row writing, and a run an hour later is given the step again.
    """
    from services.actions import auto_monitors

    if not enabled() or not action_id:
        return None
    try:
        with _org_cursor(user_id, "find") as (cur, _conn, org_id):
            action = load_action(cur, org_id, action_id)
        if not is_on(action):
            # Paused while this run was going, or it runs as often as its checks would: no checks.
            return None
        if action["owner"] != str(user_id):
            # Someone else ran it by hand. Its checks run as its owner, so its owner's run writes them.
            return None
        study = saved_study(user_id, action)
        if not study:
            return None
        mark = study_mark(action)
        with _org_cursor(user_id, "claim") as (cur, conn, org_id):
            # Locked and read again: a pause or an edit that came first leaves nothing to claim
            # for this study, and one that comes after waits, then drops the row.
            # No step for an org with no room: it could save nothing.
            locked = load_action(cur, org_id, action_id, lock=True)
            current = is_on(locked) and study_mark(locked) == mark
            room = current and _org_room(cur, org_id, action_id) > 0
            if current and not room:
                auto_monitors.note_no_room(cur, org_id, action_id, True)
            claimed = room and _claim(cur, org_id, action_id, mark)
            conn.commit()
        if not claimed:
            return None
        logger.info("%s Monitor %s writes its checks", _LOG, sanitize(action_id))
        meta = {"source": SOURCE, "action_id": action["id"], "study_mark": mark}
        # A system Aurora watches: the step makes a monitor of each of its parts too.
        from services.actions.monitor_parts import writer_step
        for_parts = writer_step(user_id, action, study)
        if for_parts:
            return for_parts, dict(meta, system=True)
        return writer_prompt(action["instructions"], study), meta
    except Exception:
        logger.exception("%s Could not give monitor %s the step that writes its checks", _LOG, sanitize(action_id))
        return None
