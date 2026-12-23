"""A monitor's checks: read-only commands and read tool calls Aurora runs with no model between the monitor's runs.

After a monitor has studied what it watches (monitor_study.py), a background run
of its own, the writer, reads the person's sentence and the study and saves up
to 25 checks, each with the answer it gives while healthy
(save_monitor_checks). The writer is not a run of the monitor: it has no
action_runs row, so it is never shown as one and never moves the schedule.

The checks decide when the monitor's run looks. They never decide what it
sees: no run that gives a verdict is told about them.

One row per monitor in monitor_checks. Its study_mark is the mark its study is
saved under, so a new sentence, which gets a new study, gets new checks:
    writing  a writer was started for this study
    ready    the writer saved at least one check
    none     the writer finished and saved none; the monitor runs on its schedule only
"""
import json
import logging
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from services.actions.monitor_study import saved_study, study_title
from services.actions.monitor_verdict import MONITOR_MODE, is_monitor, monitors_are_actions
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorChecks]"

SOURCE = "monitor_checks"
SAVE_TOOL = "save_monitor_checks"

STATE_WRITING, STATE_READY, STATE_NONE = "writing", "ready", "none"

MAX_CHECKS = 25
# Across all of an org's monitors, as for the legacy checks (detection store.MAX_ACTIVE_CHECKS_PER_ORG):
# every heartbeat runs on the shared detection queue, so one org cannot fill it.
MAX_CHECKS_PER_ORG = 200
# How often the checks run. A check that reads a span of time reads at least this much.
HEARTBEAT_SECONDS = 900
# How long one check may take, when it is saved and on every heartbeat.
CHECK_TIMEOUT_SECONDS = 15
# A writer started at most twice for one study: once, and again if the first
# left its row writing for an hour (a worker that died).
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
        "Change nothing, and do not open an incident: the monitor's own run does that.",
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
    from services.detection import PROVIDER_LAPTOP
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
    if provider == PROVIDER_LAPTOP:
        # A laptop is online only some of the time: its checks could not run on most heartbeats.
        return None, "a check runs on a connected cluster or a cloud provider, not a laptop"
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


def load_action(cur, org_id: str, action_id: str) -> Optional[Dict[str, Any]]:
    cur.execute(
        "SELECT id, name, instructions, trigger_config, enabled FROM actions WHERE id = %s AND org_id = %s",
        (action_id, org_id),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {"id": str(row[0]), "name": row[1], "instructions": row[2] or "",
            "trigger_config": parse_json(row[3]), "enabled": row[4]}


# The row is taken for a new writer when it is for another study, or when its writer
# has said nothing for an hour and has not been started twice already.
_CLAIM_SQL = """
    INSERT INTO monitor_checks (action_id, org_id, study_mark, state, tries)
    VALUES (%s, %s, %s, 'writing', 1)
    ON CONFLICT (action_id) DO UPDATE
    SET tries = CASE WHEN monitor_checks.study_mark = EXCLUDED.study_mark
                     THEN monitor_checks.tries + 1 ELSE 1 END,
        study_mark = EXCLUDED.study_mark, state = 'writing', commands = '[]'::jsonb,
        seen = '[]'::jsonb, strikes = '{}'::jsonb, beats = 0, beat_at = NULL, updated_at = NOW()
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
    """Saving would take the org past MAX_CHECKS_PER_ORG. *room*: how many it may still save here."""

    def __init__(self, room: int):
        super().__init__("org has room for %d checks" % room)
        self.room = room


_ORG_COUNT_SQL = """
SELECT COALESCE(SUM(jsonb_array_length(commands)), 0) FROM monitor_checks
WHERE org_id = %s AND state = %s AND action_id <> %s
"""


def save(user_id: str, action_id: str, mark: str, checks: List[Dict[str, Any]]) -> bool:
    """Replace the monitor's checks with *checks*. False when its sentence was changed, or the monitor deleted, meanwhile.

    Raises OrgFull, saving nothing, when the org's other monitors leave too little room.
    """
    with _org_cursor(user_id, "save") as (cur, conn, org_id):
        # The row keeps the old mark until the monitor's next run, so ask the monitor itself.
        action = load_action(cur, org_id, action_id)
        if action is None or study_mark(action) != mark:
            return False
        # One save at a time per org, so two writers cannot both take the last room.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("monitor_checks:" + org_id,))
        cur.execute(_ORG_COUNT_SQL, (org_id, STATE_READY, action_id))
        room = max(0, MAX_CHECKS_PER_ORG - int(cur.fetchone()[0]))
        if len(checks) > room:
            conn.commit()  # nothing was written; this ends the lock
            raise OrgFull(room)
        cur.execute(
            """UPDATE monitor_checks
               SET commands = %s::jsonb, state = %s, seen = '[]'::jsonb, strikes = '{}'::jsonb,
                   updated_at = NOW()
               WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state IN (%s, %s)
               RETURNING 1""",
            (json.dumps(checks), STATE_READY, action_id, org_id, mark, STATE_WRITING, STATE_READY),
        )
        saved = cur.fetchone() is not None
        conn.commit()
    return saved


_DROP_IF_OFF_SQL = """
DELETE FROM monitor_checks m USING actions a
WHERE m.action_id = %s AND a.id = m.action_id AND a.org_id = m.org_id
  AND NOT (a.enabled AND COALESCE(a.trigger_config->>'monitor', '') = 'true')
"""


def drop_if_off(cur, action_id: str) -> None:
    """Drop the checks of a monitor that is paused or is no longer a monitor.

    They would not run, and they would hold room under MAX_CHECKS_PER_ORG. Once it is
    on again, its next run writes new ones. The caller commits.
    """
    cur.execute(_DROP_IF_OFF_SQL, (action_id,))


def writer_finished(user_id: str, action_id: str, mark: str) -> None:
    """A writer ended with success. If it saved nothing, the monitor has none. Never raises."""
    try:
        with _org_cursor(user_id, "finished") as (cur, conn, org_id):
            cur.execute(
                "UPDATE monitor_checks SET state = %s, updated_at = NOW() "
                "WHERE action_id = %s AND org_id = %s AND study_mark = %s AND state = %s",
                (STATE_NONE, action_id, org_id, mark, STATE_WRITING),
            )
            conn.commit()
    except Exception:
        logger.exception("%s Could not record the end of the writer of monitor %s", _LOG, sanitize(action_id))


# --- starting the writer -------------------------------------------------------------------------

def start_run(user_id: str, org_id: str, action: Dict[str, Any], title: str, prompt: str,
              meta: Dict[str, Any]) -> str:
    """Start a background run of the writer's kind for *action*. Its session id, or '' at the owner's cap.

    The writer and the fixer are such runs: read-only, not a run of the monitor, and
    nothing is sent to anyone when they end.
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


def _start_writer(user_id: str, org_id: str, action: Dict[str, Any], study: str, mark: str) -> str:
    """Start the writer. Its session id, or '' when it did not start."""
    return start_run(user_id, org_id, action, "Checks", writer_prompt(action["instructions"], study),
                     {"study_mark": mark})


def after_monitor_run(user_id: str, action_id: str) -> str:
    """A monitor run ended with success: start its writer if its study has no checks yet. Never raises.

    So a new monitor gets checks after its study, one that already exists after
    its next run, and an edited sentence new ones after its new study.
    Returns the writer's session id, or ''.
    """
    if not enabled() or not action_id:
        return ""
    try:
        with _org_cursor(user_id, "find") as (cur, _conn, org_id):
            action = load_action(cur, org_id, action_id)
        if not action or not action["enabled"] or not is_monitor(action["trigger_config"]):
            # Paused while this run was going: a paused monitor gets no checks.
            return ""
        study = saved_study(user_id, action)
        if not study:
            return ""
        mark = study_mark(action)
        with _org_cursor(user_id, "claim") as (cur, conn, org_id):
            claimed = _claim(cur, org_id, action_id, mark)
            conn.commit()
        if not claimed:
            return ""
        session_id = ""
        try:
            session_id = _start_writer(user_id, org_id, action, study, mark)
        finally:
            if not session_id:
                # Not started (rate limit or a failure): the next run tries again.
                with _org_cursor(user_id, "unclaim") as (cur, conn, org_id):
                    cur.execute(
                        "DELETE FROM monitor_checks WHERE action_id = %s AND org_id = %s "
                        "AND study_mark = %s AND state = %s",
                        (action_id, org_id, mark, STATE_WRITING),
                    )
                    conn.commit()
        if session_id:
            logger.info("%s Writer started for monitor %s", _LOG, sanitize(action_id))
        return session_id
    except Exception:
        logger.exception("%s Could not start the writer of monitor %s", _LOG, sanitize(action_id))
        return ""
