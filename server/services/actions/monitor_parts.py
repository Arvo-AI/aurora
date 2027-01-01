"""The parts of a system: each one is a monitor of its own.

Aurora makes one monitor for a whole system (auto_monitors.py). Its first run studies the system and
writes the study in sections, one for each part (monitor_study.py). In the step that then writes the
checks, each part becomes an ordinary monitor: an action with its own sentence, study and checks, and
a row in auto_monitors that names the system's monitor (parent_id).

So a part needs no study run: its section of the system's study is saved under its own title, its
checks are ready, and its daily runs, incidents, mute and delete are those of any monitor.

A monitor a person made has no row of kind monitor in auto_monitors. system_of() is None for it,
and nothing here touches it.
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from services.actions import auto_monitors, monitor_checks
from services.actions.monitor_study import study_title
from services.actions.monitor_verdict import MONITOR_MODE
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorParts]"

# Per system. Each part is a run a day on the monitor model, and up to MAX_CHECKS checks.
MAX_PARTS = 10
_SYSTEM_CHARS, _PART_CHARS, _WATCH_CHARS = 160, 90, 500
_DAY_SECONDS = 86400

SAVED, EXISTS, DELETED, FULL, STALE, UNKNOWN = "saved", "exists", "deleted", "full", "stale", "unknown"


def makes_parts() -> bool:
    """Whether a system's study makes monitors of its parts: automatic monitors and checks are both on."""
    return auto_monitors.enabled() and monitor_checks.enabled()


# --- the study's sections ------------------------------------------------------------------------

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def _plain(name: Any) -> str:
    """A heading or a name as it is compared: without its case, its Markdown marks and double spaces."""
    return " ".join(re.sub(r"[*_`]", "", str(name or "")).split()).casefold()


def _is_heading(line: str) -> bool:
    return not line.startswith("    ") and line.lstrip(" ").startswith(("## ", "##\t"))


def _section_of(line: str) -> Optional[Tuple[str, str]]:
    """("system" | "front" | "part", the part's name) when this line begins a section, else None."""
    if not _is_heading(line):
        return None
    heading = " ".join(re.sub(r"[*`]", "", line.strip().strip("#")).split())
    if _plain(heading) in ("system", "front door"):
        return ("system" if _plain(heading) == "system" else "front"), ""
    kind, colon, name = heading.partition(":")
    return ("part", name.strip()) if colon and _plain(kind) == "part" and name.strip() else None


def split_study(study: str) -> Dict[str, Any]:
    """{"system": text, "front": text, "parts": {name: text}} of a system's study.

    Nothing the study says is lost. Any other heading stays in the section it is in, but one after the last part is
    about the whole system, and so is what comes before the first section. Unless an earlier part has a heading of that
    name: it is then one the parts use inside themselves, and the last part keeps its own. Two sections of one name are one.
    A heading inside a code block is part of that block, unless the block is never closed.
    """
    found, closed = _sections(study or "", True)
    return found if closed else _sections(study, False)[0]


def _sections(study: str, fences: bool) -> Tuple[Dict[str, Any], bool]:
    """(the sections, whether every code block was closed)."""
    found: Dict[str, Any] = {"system": "", "front": "", "parts": {}}
    blocks, closed = _blocks(study, fences)
    last_part = max((i for i, (section, other, _text) in enumerate(blocks) if section and section[0] == "part" and not other),
                    default=-1)
    of_parts = {_first_line(text) for section, other, text in blocks[:max(last_part, 0)] if other and section[0] == "part"}
    around = {"before": "", "after": ""}
    for i, (section, other, text) in enumerate(blocks):
        if section is None:
            around["before"] += text
        elif other and section[0] == "part" and i > last_part and _first_line(text) not in of_parts:
            around["after"] += text
        else:
            _add(found, section, text)
    if found["system"].strip():
        found["system"] = around["before"] + found["system"] + around["after"]
    elif around["after"]:
        _add(found, blocks[last_part][0], around["after"])  # no section on the system to hold it
    parts = {name: text.strip() for name, text in found["parts"].items() if text.strip()}
    return {"system": found["system"].strip(), "front": found["front"].strip(), "parts": parts}, closed


def _first_line(text: str) -> str:
    return _plain(text.partition("\n")[0].strip().strip("#"))


def _blocks(study: str, fences: bool) -> Tuple[List[Tuple[Optional[Tuple[str, str]], bool, str]], bool]:
    """([(the section it is in, whether it is under another heading, text)], whether every code block was closed).
    The section is None for what comes before the first one."""
    blocks: List[Tuple[Optional[Tuple[str, str]], bool, str]] = [(None, False, "")]
    fence = ""
    for line in study.splitlines():
        was_in, fence = fence, _fence_after(fence, line) if fences else ""
        plain = not was_in and not fence
        section, other, text = blocks[-1]
        begins = _section_of(line) if plain else None
        if begins:
            blocks.append((begins, False, ""))
        elif plain and section and _is_heading(line):
            blocks.append((section, True, line + "\n"))
        else:
            blocks[-1] = (section, other, text + line + "\n")
    return blocks, not fence


def _fence_after(fence: str, line: str) -> str:
    """The marks of the code block that is open after this line, or ''."""
    mark = _FENCE.match(line)
    if not mark:
        return fence
    if not fence:
        return mark.group(1)
    return "" if line.strip() == mark.group(1) and mark.group(1).startswith(fence) else fence


def _add(found: Dict[str, Any], section: Tuple[str, str], text: str) -> None:
    """Add *text* to the section, a part under the spelling it was first given."""
    kind, name = section
    if kind != "part":
        found[kind] += text
        return
    name = next((known for known in found["parts"] if _plain(known) == _plain(name)), name)
    found["parts"][name] = found["parts"].get(name, "") + text


def _in_study(study: str, part: str) -> Optional[str]:
    """The part's name as the study spells it, or None when the study has no such part."""
    return next((name for name in split_study(study)["parts"] if _plain(name) == _plain(part)), None)


def part_study(study: str, part: str) -> str:
    """What the monitor of this part is handed on every run. The whole study when it has no such sections."""
    sections = split_study(study)
    own = next((text for name, text in sections["parts"].items() if _plain(name) == _plain(part)), "")
    if not own or not sections["system"]:
        return study
    return "## Part: %s\n%s\n\n## The system it belongs to (context, not your checks)\n%s" % (part, own, sections["system"])


def system_study(study: str, parts: List[str]) -> str:
    """What the system's own monitor is handed once its parts have monitors: the system, its front door, and the
    names of the parts others watch. A part that got no monitor keeps its section, since nobody else looks at it."""
    sections = split_study(study)
    if not parts or not sections["system"] or not sections["front"]:
        return study
    watched = {_plain(name) for name in parts}
    alone = ["## Part: %s\n%s" % (name, text) for name, text in sections["parts"].items() if _plain(name) not in watched]
    return "\n\n".join([
        "## System\n" + sections["system"],
        "## Front door\n" + sections["front"],
        *alone,
        "## Parts that have a monitor of their own\n"
        "Their own monitors run their checks: do not repeat them. Look at one only when what you see points to it.\n"
        + "\n".join("- " + name for name in parts),
    ])


# --- which monitor is a system -------------------------------------------------------------------

def system_of(user_id: str, action_id: str) -> Optional[Dict[str, Any]]:
    """{account, why, parts} when this monitor is one Aurora made of a whole system, else None: one a person
    made, and the monitor of a part. *parts*: the names of those that have a monitor, or had one a person deleted."""
    with monitor_checks._org_cursor(user_id, "system") as (cur, _conn, org_id):
        cur.execute("SELECT account, why FROM auto_monitors WHERE org_id = %s AND kind = 'monitor' AND action_id = %s "
                    "AND parent_id IS NULL", (org_id, action_id))
        row = cur.fetchone()
        if not row:
            return None
        return {"account": row[0] or "", "why": row[1] or "", "parts": _part_names(cur, org_id, action_id)}


def _part_names(cur, org_id: str, system_id: str) -> List[str]:
    cur.execute("SELECT COALESCE(details->>'part', service) FROM auto_monitors WHERE org_id = %s AND kind = 'monitor' "
                "AND parent_id = %s ORDER BY created_at, service", (org_id, system_id))
    return [row[0] for row in cur.fetchall()]


def for_run(user_id: str, action: Dict[str, Any], study: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(the system to study, the study to hand over) for a run of this monitor. (None, *study*) for every monitor
    that is not a system, and when that cannot be read: a run is not lost for it."""
    try:
        system = system_of(user_id, action["id"])
    except Exception:
        logger.exception("%s Could not read whether monitor %s is a system", _LOG, sanitize(action["id"]))
        return None, study
    if not system:
        return None, study
    if study is None:
        return (system if makes_parts() else None), None
    return None, system_study(study, system["parts"])


# --- the step that writes the checks -------------------------------------------------------------

def writer_prompt(sentence: str, study: str) -> str:
    """The step's prompt for a system: the one of any monitor, asked once for each part."""
    parts = list(split_study(study)["parts"])[:MAX_PARTS]
    return "\n".join([
        monitor_checks.CHECKS_STEP,
        "It is about what Aurora set out to watch:",
        "",
        sentence.strip(),
        "",
        "----- study -----",
        study.strip(),
        "----- end of study -----",
        "",
        "Aurora studied this system. The study is between the lines above. Now make a monitor of each of its parts.",
        "Call save_monitor_checks once for each part, in this order, and then once more without `part` for the system's own",
        "list, which is its front door: whether the people who use it get what they need.",
        *("- %s" % name for name in parts),
        "With each part send `watch`: one plain sentence saying what must keep working there. Its monitor is made when",
        "its checks are saved. Each answer names the parts still to save. Go on until none is left.",
        "",
        "The checks are commands Aurora will run by itself every 15 minutes, with no model, between a monitor's runs.",
        "When one of them is off, that monitor is run to look.",
        "- Each check is one read-only command that answers once and exits, with its output shaped to one",
        "  number or a short text, and the answer it gives while healthy.",
        "- Go through the ways of failing the study lists for the part, the quiet ones included. Each gets a check that",
        "  reads the thing itself, not only a sign that something changed. What cannot be read that way, leave out.",
        "  A failure that has already happened once is the first thing to have a check for.",
        "- A check reads whether the thing is working, not what shape it has today. One that would go off on a normal",
        "  deploy, restart or scale-up is a bad check. That a process is up does not show that it does its work.",
        "- The study's own checks are where to start. Use only commands you ran yourself in this run and saw work.",
        "- Five to ten is typical for a part. Fewer is right when fewer cover it. Put no check in two lists.",
        "",
        "Every command is run once when you save. One that cannot run is refused. One that is off right now is reported",
        "back: correct its healthy answer, unless what it shows is a real problem. Saving the same part again replaces",
        "its whole list, so send the full corrected list.",
        "Change nothing else, open no incident and give no new verdict: the one above stands.",
        "",
        "A command can also be one call of a read tool you used in this run (Datadog, New Relic, Elastic,",
        "RabbitMQ, an incident platform, ...): give its tool, args and a path to the one value it reads.",
    ])


def is_system_writer(meta: Any) -> bool:
    """Whether a run with this trigger metadata is the step of a system (monitor_checks.after_monitor_run)."""
    return isinstance(meta, dict) and meta.get("system") is True


def writer_step(user_id: str, action: Dict[str, Any], study: str) -> Optional[str]:
    """The prompt of the step when this monitor is a system whose study names parts, else None."""
    if not makes_parts() or not split_study(study)["parts"] or not system_of(user_id, action["id"]):
        return None
    return writer_prompt(action["instructions"], study)


# --- saving one part -----------------------------------------------------------------------------

def save_part(user_id: str, session_id: str, system_id: str, mark: str, part: str, watch: str,
              checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Make the monitor of one part, or replace the checks this same step saved for it.

    {"status": ..., "left": [the parts still to save]}, where status is SAVED (with "alert_id", and "made"
    when it is new), EXISTS (it has a monitor from before, which stays as it is), DELETED (a person deleted it),
    FULL (with "room", how many checks would fit, "why", and the "alert_id" of a part that keeps its list), UNKNOWN (the study has no such part) or STALE (the system's sentence was changed, or
    its monitor paused or deleted). One transaction: a monitor is never left without its study and its checks.
    """
    with monitor_checks._org_cursor(user_id, "part") as (cur, conn, org_id):
        system = monitor_checks.load_action(cur, org_id, system_id, lock=True)
        study = _study_in(cur, org_id, system) if system else ""
        name = _in_study(study, part)
        if not study or not monitor_checks.is_on(system) or monitor_checks.study_mark(system) != mark:
            conn.rollback()
            return {"status": STALE, "left": []}
        if not name:
            conn.rollback()
            return {"status": UNKNOWN, "left": list(split_study(study)["parts"])[:MAX_PARTS]}
        # In this order everywhere: what makes monitors, then what counts checks.
        for lock in ("make-monitor:", "monitor_checks:"):
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock + org_id,))
        done = _save(cur, org_id, session_id, system, study, name, watch, checks)
        # A longer list that does not fit leaves the part its monitor, with the list it has.
        _note_left_out(cur, org_id, system_id, name, done["status"] == FULL and not done.get("alert_id"))
        done["left"] = _still_to_save(cur, org_id, system, study)
        conn.commit()
    logger.info("%s A part of system %s: %s", _LOG, sanitize(system_id), done["status"])
    return done


def _study_in(cur, org_id: str, action: Dict[str, Any]) -> str:
    """The monitor's saved study, read in this transaction."""
    cur.execute("SELECT content FROM artifacts WHERE org_id = %s AND category = 'artifact' AND title = %s",
                (org_id, study_title(action)))
    return (cur.fetchone() or [""])[0] or ""


def _full_name(system: str, part: str) -> str:
    return "%s: %s" % (auto_monitors._line(system, _SYSTEM_CHARS), auto_monitors._line(part, _PART_CHARS))


def _save(cur, org_id: str, session_id: str, system: Dict[str, Any], study: str, part: str, watch: str,
          checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    name = _full_name(system["name"], part)
    before = _from_before(cur, org_id, system["id"], part, name)
    if before and (before["state"] != EXISTS or before["session_id"] != session_id):
        return {"status": before["state"]}
    own = before["action_id"] if before else ""
    room = min(auto_monitors.room_left(cur, org_id, own, part_of=system["id"]),
               monitor_checks._org_room(cur, org_id, own or system["id"]))
    if len(checks) > room:
        return {"status": FULL, "room": max(0, room), "why": "checks", "alert_id": own}
    if own:
        return {"status": SAVED if _replace_checks(cur, org_id, own, checks) else EXISTS, "alert_id": own}
    if len(auto_monitors._parts_of(cur, org_id, system["id"])) >= MAX_PARTS:
        return {"status": FULL, "room": 0, "why": "parts"}
    return {"status": SAVED, "made": name,
            "alert_id": _make(cur, org_id, session_id, system, study, part, name, watch, checks)}


def _from_before(cur, org_id: str, system_id: str, part: str, name: str) -> Optional[Dict[str, str]]:
    """What is known of a monitor of this part: that it EXISTS, or that a person DELETED it. By its exact name, and by
    the system and the part when the system was renamed since."""
    cur.execute(
        "SELECT m.session_id, a.id::text FROM auto_monitors m LEFT JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind IN ('monitor', 'deleted') AND (lower(m.service) = lower(%s) "
        "OR (m.parent_id = %s AND lower(m.details->>'part') = lower(%s))) ORDER BY a.id IS NULL, m.created_at LIMIT 1",
        (org_id, name, system_id, part))
    row = cur.fetchone()
    if row and row[1]:
        return {"state": EXISTS, "session_id": row[0] or "", "action_id": row[1]}
    # One a person made under this name watches it, whatever they deleted before.
    cur.execute("SELECT id::text FROM actions WHERE org_id = %s AND lower(name) = lower(%s) "
                "AND trigger_config->>'monitor' = 'true' LIMIT 1", (org_id, name))
    by_hand = cur.fetchone()
    if by_hand:
        return {"state": EXISTS, "session_id": "", "action_id": by_hand[0]}
    return {"state": DELETED, "session_id": "", "action_id": ""} if row else None


def _replace_checks(cur, org_id: str, action_id: str, checks: List[Dict[str, Any]]) -> bool:
    """False when a person changed or paused the part meanwhile: it then stays as they left it."""
    action = monitor_checks.load_action(cur, org_id, action_id, lock=True)
    if not monitor_checks.is_on(action):
        return False
    return monitor_checks.put_checks(cur, org_id, action_id, monitor_checks.study_mark(action), checks, beat_now=True)


def _make(cur, org_id: str, session_id: str, system: Dict[str, Any], study: str, part: str, name: str, watch: str,
          checks: List[Dict[str, Any]]) -> str:
    """The part's monitor, its study, its checks and its row. Its first run is then an ordinary later run."""
    from services.artifacts.store import upsert_artifact_by_title

    config = {"interval_seconds": system["trigger_config"].get("interval_seconds") or _DAY_SECONDS, "monitor": True}
    sentence = auto_monitors._line(watch, _WATCH_CHARS)
    cur.execute(
        "INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, trigger_config, mode) "
        "VALUES (%s, %s, %s, %s, 'on_schedule', %s, %s) RETURNING id::text",
        (org_id, system["owner"], name, sentence, json.dumps(config), MONITOR_MODE))
    action = {"id": cur.fetchone()[0], "instructions": sentence}
    upsert_artifact_by_title(cur, org_id, system["owner"], study_title(action), part_study(study, part),
                             source="agent", session_id=session_id)
    # beat_at: its first heartbeat is a whole beat away, so a list that is corrected meanwhile starts no run.
    cur.execute("INSERT INTO monitor_checks (action_id, org_id, study_mark, state, commands, beat_at) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, NOW())",
                (action["id"], org_id, monitor_checks.study_mark(action), monitor_checks.STATE_READY, json.dumps(checks)))
    cur.execute(
        "INSERT INTO auto_monitors (org_id, kind, service, account, why, action_id, session_id, parent_id, details) "
        "SELECT %s, 'monitor', %s, m.account, '', %s, %s, %s, %s::jsonb FROM auto_monitors m "
        "WHERE m.org_id = %s AND m.kind = 'monitor' AND m.action_id = %s AND m.parent_id IS NULL RETURNING 1",
        (org_id, name, action["id"], session_id, system["id"], json.dumps({"part": part}), org_id, system["id"]))
    if not cur.fetchone():
        raise RuntimeError("monitor %s is not one Aurora made of a system" % system["id"])
    return action["id"]


def _left_out(cur, org_id: str, system_id: str) -> List[str]:
    cur.execute("SELECT details->'left_out' FROM auto_monitors WHERE org_id = %s AND kind = 'monitor' AND action_id = %s",
                (org_id, system_id))
    return monitor_checks.parse_json((cur.fetchone() or [None])[0]) or []


def _note_left_out(cur, org_id: str, system_id: str, part: str, left_out: bool) -> None:
    """Keep on the system's row which parts there was no room for: a chat that asks is told (auto_monitors.last_run)."""
    had = _left_out(cur, org_id, system_id)
    names = [name for name in had if _plain(name) != _plain(part)] + ([part] if left_out else [])
    if names != had:
        cur.execute("UPDATE auto_monitors SET details = details || %s::jsonb WHERE org_id = %s AND kind = 'monitor' "
                    "AND action_id = %s", (json.dumps({"left_out": names}), org_id, system_id))


def _still_to_save(cur, org_id: str, system: Dict[str, Any], study: str) -> List[str]:
    """The study's parts that have no monitor, were not deleted by a person, and were not refused for want of room."""
    refused = {_plain(name) for name in _left_out(cur, org_id, system["id"])}
    return [name for name in list(split_study(study)["parts"])[:MAX_PARTS] if _plain(name) not in refused
            and not _from_before(cur, org_id, system["id"], name, _full_name(system["name"], name))]
