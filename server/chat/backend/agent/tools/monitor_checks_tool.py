"""save_monitor_checks: how the writer of a monitor's checks saves them (services/actions/monitor_checks.py).

Offered only to the writer's run, and it only works inside it: the monitor it
saves for comes from the run's trigger, never from the model. Every check is
run once before it is saved, the way the heartbeat will run it.
"""
import json
import logging
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr

from services.actions import monitor_checks, monitor_fixer, monitor_parts
from services.detection import STATUS_ERROR, STATUS_FAIL, window
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[MonitorChecksTool]"

_OFF = json.dumps({"error": "Monitor checks are turned off on this install."})
_NOT_WRITER = json.dumps({"error": "Only the run Aurora starts to write a monitor's checks can save them."})
_NO_USER_CTX = json.dumps({"error": "No user context available."})


class MonitorCheck(BaseModel):
    name: str = Field(description="A short name, unique in this list.")
    provider: str = Field(default="", description=(
        "For a command: where it runs, a cloud_exec provider (aws, gcp, azure, ...), 'onprem_kubectl' "
        "for a cluster from get_connected_clusters, or 'laptop' for a command you ran with laptop_exec "
        "(it is skipped while the laptop is closed). Leave empty for a tool check."
    ))
    target: str = Field(default="", description=(
        "For a command: the cluster_id for onprem_kubectl (required). For a cloud provider, optionally the "
        "account or subscription id to run against."
    ))
    command: str = Field(default="", description=(
        "A read-only command, as you passed it to cloud_exec or on_prem_kubectl, that answers once and "
        "exits. Shape its output to one number or a short text. A cloud provider's command runs with no "
        "shell, so no pipes: shape it with the CLI's own options (--query, --format, --filter, --output "
        "text). onprem_kubectl may pipe into grep, wc, head, tail, sort or uniq, and nothing else. "
        "Leave empty for a tool check."
    ))
    tool: str = Field(default="", description=(
        "In place of a command: the read-only tool to call, as you called it in this run (query_datadog, "
        "query_newrelic, elastic_esql, rabbitmq_get_queue, list_incidentio_incidents, ..., or "
        "mcp_call_tool for a read tool of a connected MCP server, with its server, tool and arguments as args)."
    ))
    args: Dict[str, Any] = Field(default_factory=dict, description=(
        "The tool's arguments, as you passed them. A span of time is given relative to now (-1h, "
        "'1 hour ago'), at least 15 minutes."
    ))
    path: str = Field(default="", description=(
        "A JMESPath to the one value the check compares, in the tool's JSON answer (e.g. "
        "\"length(incidents[?status=='active'])\" or 'data.series[0].pointlist[-1][1]'). A list it selects "
        "is one line per item. Empty compares the whole answer."
    ))
    expect: str = Field(description="How to read the output: 'number', 'lines' (count of non-empty lines) or 'text'.")
    op: str = Field(description=(
        "The HEALTHY condition, output <op> value. number and lines: lt, lte, gt, gte, eq, ne. "
        "text: contains, not_contains, eq, ne, empty, not_empty."
    ))
    # Strict: lax parsing would turn `false` into the threshold 0.0 and "300" into 300.
    value: StrictFloat | StrictInt | StrictStr | None = Field(
        default=None, description="What the output is compared with. Omit for empty / not_empty.",
    )
    window_seconds: StrictInt = Field(default=0, description=(
        "For a command that reads a span of time (logs, events, metrics): the span in seconds, at least "
        "%d. Put {from} and {to} in the command where its start and end go: RFC 3339 UTC, or "
        "{from_epoch}/{to_epoch} for epoch seconds, or {from_epoch_ms}/{to_epoch_ms} for milliseconds. "
        "Aurora fills them in on every run. Leave 0 for a command that reads the present."
        % monitor_checks.HEARTBEAT_SECONDS
    ))


class SaveMonitorChecksArgs(BaseModel):
    checks: List[MonitorCheck] = Field(description=(
        "The full list, at most %d. It replaces the list saved before." % monitor_checks.MAX_CHECKS
    ))


class SaveSystemChecksArgs(SaveMonitorChecksArgs):
    """For a system Aurora watches, whose parts become monitors (services/actions/monitor_parts.py)."""
    part: str = Field(default="", description=(
        "The part these checks are for, named as in the study. Leave empty for the system's own list, which comes last."
    ))
    watch: str = Field(default="", description="With part: one plain sentence saying what must keep working there.")


def _checks_meta() -> Dict[str, Any]:
    """The trigger metadata of this session when it is a writer or a fixer, else {}."""
    from utils.cloud.cloud_utils import get_state_context

    state = get_state_context()
    if state is None or getattr(state, "trigger_source", None) != monitor_checks.SOURCE:
        return {}
    meta = getattr(state, "trigger_metadata", None)
    return meta if isinstance(meta, dict) else {}


def _writer_run() -> Optional[Tuple[str, str]]:
    """(monitor id, study mark) when this session is the writer of a monitor's checks, else None."""
    meta = _checks_meta()
    # A fixer changes its one check only.
    if monitor_fixer.is_fixer(meta) or not meta.get("action_id") or not meta.get("study_mark"):
        return None
    return str(meta["action_id"]), str(meta["study_mark"])


def _fixer_run() -> Optional[Dict[str, str]]:
    """{action_id, study_mark, fix} when this session is a fixer, else None. *fix* is its token."""
    meta = _checks_meta()
    if not monitor_fixer.is_fixer(meta):
        return None
    run = {k: meta.get(k) for k in ("action_id", "study_mark", "fix")}
    return run if all(isinstance(v, str) and v for v in run.values()) else None


def _names(key: str) -> List[str]:
    """The names under *key* of this fixer's trigger: `names` it was given, `off` those that went off."""
    names = _checks_meta().get(key)
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def _gate_refusal(user_id: str, check: Dict[str, Any]) -> str:
    """Why the full command gate refuses this check, or ''.

    The LLM judge runs here, with the writer's conversation to judge against.
    The heartbeat then skips only the judge, and only for this exact command.
    """
    from services.detection.execution import gated_form
    from utils.auth.command_gate import gate_command

    gate = gate_command(
        user_id=user_id, tool_name=monitor_checks.SAVE_TOOL, shell=False,
        command=gated_form(check["provider"], window.render(check["command"], check["window_seconds"])),
    )
    return "" if gate.allowed else (gate.block_reason or "refused by the command policy")


def _run_all(user_id: str, action_id: str, checks: List[Dict[str, Any]]):
    """Run each check once. ([kept], [{name, why}] refused, [{name, answer}] off right now)."""
    from services.detection.execution import judge, release_pod

    kept, refused, off = [], [], []
    pod = monitor_checks.pod_id(action_id)
    try:
        for check in checks:
            # A tool check runs no command. Its tool is a read-only one (services/detection/tool_check.py).
            why = "" if check.get("tool") else _gate_refusal(user_id, check)
            if why:
                refused.append({"name": check["name"], "why": why})
                continue
            verdict = judge(check, user_id, pod, timeout=monitor_checks.CHECK_TIMEOUT_SECONDS, keep_pod=True)
            if verdict.status == STATUS_ERROR:
                refused.append({"name": check["name"], "why": "could not run: %s" % (verdict.detail or "error")})
                continue
            kept.append(check)
            if verdict.status == STATUS_FAIL:
                off.append({"name": check["name"], "answer": verdict.observed, "detail": verdict.detail})
    finally:
        # One pod for the whole list.
        release_pod(user_id, pod)
    return kept, refused, off


def _org_full(room: int) -> str:
    """What the writer is told when the org's other monitors leave *room* checks for this one."""
    if not room:
        return json.dumps({"error": "This organization's other monitors leave no room for more checks, so nothing was "
                                    "saved. Stop: this monitor runs on its schedule."})
    return json.dumps({"error": "Not saved: with the checks this organization's other monitors have, this monitor "
                                "has room for %d. Send only the %d that cover the most." % (room, room)})


def _tried(user_id: str, action_id: str, checks: Optional[List[Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
    """Run each check once: (those that can be saved, what the answer says of the rest, '') or ([], {}, the error)."""
    raw = [c.model_dump() if isinstance(c, BaseModel) else c for c in (checks or [])]
    if not raw:
        return [], {}, json.dumps({"error": "Send at least one check."})
    if len(raw) > monitor_checks.MAX_CHECKS:
        return [], {}, json.dumps({"error": "At most %d checks. Keep the ones that cover the most." % monitor_checks.MAX_CHECKS})
    cleaned, refused = monitor_checks.clean_commands(raw)
    try:
        kept, not_run, off = _run_all(user_id, action_id, cleaned)
    except Exception:
        logger.exception("%s Could not run the checks of monitor %s", _LOG, sanitize(action_id))
        return [], {}, json.dumps({"error": "The checks could not be run. Try again."})
    refused += not_run
    if not kept:
        return [], {}, json.dumps({"error": "None of these checks could be saved.", "refused": refused})
    notes: Dict[str, Any] = {"refused": refused} if refused else {}
    if off:
        notes["off_now"] = off
        notes["note"] = ("These are off right now and were saved as they are. Correct a healthy answer, "
                         "unless what it shows is a real problem, and send the full list again.")
    return kept, notes, ""


_STALE = json.dumps({"error": "This monitor's sentence was changed, or the monitor deleted, while you were "
                              "writing, so nothing was saved. Stop: if it is still there, its next run "
                              "studies it again and starts a new writer."})
_SAVE_FAILED = json.dumps({"error": "The checks could not be saved. Try again."})


def save_monitor_checks(checks: Optional[List[Any]] = None, user_id: Optional[str] = None, part: str = "",
                        watch: str = "", **_kwargs) -> str:
    """Run each check once and save the ones that ran, replacing the monitor's list."""
    if not user_id:
        return _NO_USER_CTX
    if not monitor_checks.enabled():
        return _OFF
    writer = _writer_run()
    if writer is None:
        return _NOT_WRITER
    action_id, mark = writer
    of_part = " ".join(part.split()) if monitor_parts.is_system_writer(_checks_meta()) else ""
    if of_part and not watch.strip():
        return json.dumps({"error": "With part, send watch: one plain sentence saying what must keep working there."})
    kept, notes, error = _tried(user_id, action_id, checks)
    if error:
        return error
    if of_part:
        return _save_part(user_id, action_id, mark, of_part, watch, kept, notes)
    try:
        saved = monitor_checks.save(user_id, action_id, mark, kept)
    except monitor_checks.OrgFull as full:
        return _org_full(full.room)
    except Exception:
        logger.exception("%s Could not save the checks of monitor %s", _LOG, sanitize(action_id))
        return _SAVE_FAILED
    return json.dumps({"saved": len(kept), **notes}) if saved else _STALE


def _save_part(user_id: str, action_id: str, mark: str, part: str, watch: str, kept: List[Dict[str, Any]],
               notes: Dict[str, Any]) -> str:
    """Save the list of one part of a system, which makes its monitor. The answer names the parts still to save."""
    from utils.cloud.cloud_utils import get_state_context

    session_id = str(getattr(get_state_context(), "session_id", "") or "")
    try:
        done = monitor_parts.save_part(user_id, session_id, action_id, mark, part, watch, kept)
    except Exception:
        logger.exception("%s Could not save a part of monitor %s", _LOG, sanitize(action_id))
        return _SAVE_FAILED
    if done["status"] == monitor_parts.STALE:
        return _STALE
    if done.get("made"):
        _audit_part(user_id, done["alert_id"], watch)
    answer = dict({"saved": len(kept), **notes} if done["status"] == monitor_parts.SAVED else _not_saved(done))
    return json.dumps(dict(answer, part=part, still_to_save=done["left"] or "only the system's own list, without part"))


def _not_saved(done: Dict[str, Any]) -> Dict[str, Any]:
    if done["status"] == monitor_parts.EXISTS:
        return {"not_saved": "This part has a monitor from before, which stays as it is. Go on with the next."}
    if done["status"] == monitor_parts.DELETED:
        return {"not_saved": "A person deleted the monitor of this part, so it is not made again. Go on with the next."}
    if done["status"] != monitor_parts.FULL:
        return {"error": "The study has no part of that name. Use a name from its headings."}
    if done["why"] == "parts":
        return {"not_saved": "This system has %d parts with a monitor, the most it may have. Go on with its own list."
                             % monitor_parts.MAX_PARTS}
    if not done["room"]:
        return {"not_saved": "There is no room for more checks in this organization. Go on with the system's own list."}
    return {"not_saved": "There is room for %d checks here. Send the %d that cover the most, or go on with the next part."
                         % (done["room"], done["room"])}


def _audit_part(user_id: str, alert_id: str, watch: str) -> None:
    from routes.audit_routes import record_audit_event
    from utils.auth.stateless_auth import get_org_id_for_user

    record_audit_event(get_org_id_for_user(user_id), user_id, "alert_create", "aurora", alert_id,
                       {"watch": watch, "by": "auto_monitors"})


# --- the fixer's tool ----------------------------------------------------------------------------

_NOT_FIXER = json.dumps({"error": "Only the run Aurora starts to fix a monitor's checks can change them."})


REPLACE, REMOVE, WAS_RIGHT, ADD = "replace", "remove", "was_right", "add"


class FixMonitorCheckArgs(BaseModel):
    name: str = Field(description="The name of the check, one of those you were given. For add: a new name.")
    action: Literal["replace", "remove", "was_right", "add"] = Field(description=(
        "replace: put the corrected check in its place. remove: take the check away. was_right: for a "
        "check that went off, it was right and the run missed something, so the monitor looks again. "
        "add: a new check, for something important that no check covers."
    ))
    check: Optional[MonitorCheck] = Field(default=None, description=(
        "For replace: the corrected check. It takes the old one's place and keeps its name. "
        "For add: the new check."
    ))


def _tried_fix(user_id: str, action_id: str, name: str, check: Any,
               went_off: bool) -> Tuple[Optional[Dict[str, Any]], str]:
    """The corrected check, run once before it is saved: (the check, "") or (None, the error to return)."""
    raw = check.model_dump() if isinstance(check, BaseModel) else dict(check)
    raw["name"] = name
    cleaned, refused = monitor_checks.clean_commands([raw])
    if refused:
        return None, json.dumps({"error": "Not saved.", "refused": refused})
    try:
        kept, not_run, off = _run_all(user_id, action_id, cleaned)
    except Exception:
        logger.exception("%s Could not run the fix of monitor %s", _LOG, sanitize(action_id))
        return None, json.dumps({"error": "The check could not be run. Try again."})
    if not_run:
        return None, json.dumps({"error": "Not saved.", "refused": not_run})
    if off and went_off:
        # One that could not run before may be off now: the monitor's run then looks.
        return None, json.dumps({"error": "It is off right now, when the run found nothing wrong, so it was not "
                                          "saved. Correct it, remove the check, or say it was right.",
                                 "off_now": off})
    return kept[0], ""


def _changed(run: Dict[str, str], user_id: str, name: str, action: str, check: Any) -> str:
    """Do what the fixer asked for one of its checks. The answer it is given."""
    action_id, went_off = run["action_id"], name in _names("off")
    if action == WAS_RIGHT:
        if not went_off:
            return json.dumps({"error": "was_right is for a check that went off. This one could not run: "
                                        "replace it, remove it, or leave it."})
        done = monitor_fixer.was_right(user_id, action_id, run["study_mark"], run["fix"], name)
        said = {"was_right": name, "note": "Its strike is cleared and the monitor will look again."}
    else:
        new_check = None
        if action == REPLACE:
            if check is None:
                return json.dumps({"error": "replace needs the corrected check."})
            new_check, error = _tried_fix(user_id, action_id, name, check, went_off)
            if error:
                return error
        done = monitor_fixer.replace(user_id, action_id, run["study_mark"], run["fix"], name, new_check)
        said = {"replaced" if new_check else "removed": name}
    if not done:
        return json.dumps({"error": "This monitor's checks or sentence changed since you were started, or the "
                                    "check is gone, so nothing was changed for it."})
    return json.dumps(said)


def _added(run: Dict[str, str], user_id: str, name: str, check: Any) -> str:
    """Add a check the fixer found missing. The answer it is given."""
    if check is None:
        return json.dumps({"error": "add needs the new check."})
    # Refused when it is off right now: nothing is known to be wrong.
    new_check, error = _tried_fix(user_id, run["action_id"], name, check, True)
    if error:
        return error
    try:
        done = monitor_fixer.add(user_id, run["action_id"], run["study_mark"], run["fix"], new_check)
    except monitor_checks.OrgFull:
        return json.dumps({"error": "There is no room for another check. Remove one first, or leave it."})
    if not done:
        return json.dumps({"error": "Not added: a check already has that name, or this monitor's checks or "
                                    "sentence changed since you were started."})
    return json.dumps({"added": new_check["name"]})


def fix_monitor_check(name: str = "", action: str = "", check: Optional[Any] = None,
                      user_id: Optional[str] = None, **_kwargs) -> str:
    """Replace or remove one of the checks this fixer was started for, say it was right, or add a missing one."""
    if not user_id:
        return _NO_USER_CTX
    if not monitor_checks.enabled():
        return _OFF
    run = _fixer_run()
    if run is None:
        return _NOT_FIXER
    given = _names("names")
    if action not in (REPLACE, REMOVE, WAS_RIGHT, ADD):
        return json.dumps({"error": "action is replace, remove, was_right or add."})
    if action != ADD and name not in given:
        return json.dumps({"error": "You were not given a check with that name. Yours: %s." % ", ".join(given)})
    try:
        if action == ADD:
            return _added(run, user_id, name, check)
        return _changed(run, user_id, name, action, check)
    except Exception:
        logger.exception("%s Could not change a check of monitor %s", _LOG, sanitize(run["action_id"]))
        return json.dumps({"error": "The check could not be changed. Try again."})
