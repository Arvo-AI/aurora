"""One change that waits for a person's YES, by text.

The "confirm" chat mode reads as Ask mode does, with its read-only cloud
credentials, and what Ask mode refuses is asked about. The tool call, with its exact arguments,
is kept on the chat (``chat_sessions.pending_turn``) and the run ends, so no worker
waits. Only the approved call runs in Agent mode.
Aurora's own code, not the model, writes the question under the answer. A YES
from the same person and phone then runs that call once.
A change that deletes something waits for its exact name instead of a YES.

    proposed -> asked -> approved -> taken -> ran -> done      (or dropped)

Each step is one UPDATE that names the step before it, so of two workers, two
deliveries or two YESes only one moves it on. Nothing goes back: a call that may
have run is never run again.
"""

import contextvars
import functools
import json
import logging
import re
import shlex
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

MODE = "confirm"
WAIT_SECONDS = 600
# Longer than this it cannot be shown whole, and nobody approves half a command.
MAX_QUESTION_CHARS = 1000
_YES = frozenset({"yes", "y", "yep", "yeah", "sure", "ok yes", "okay yes", "yes ok", "yes do it", "do it", "go ahead", "yes go ahead"})
_AROUND_YES = re.compile(r"[\s.!,\u2705\U0001F44D\U0001F3FB-\U0001F3FF\U0001F64F]+|\b(?:thanks|thank you|please)\b", re.IGNORECASE)
_NO = re.compile(r"\b(no|nope|wait|hold|don['\u2019]?t|do not|not (yet|now)|leave it|forget it|undo|stop|cancel|never ?mind"
                 r"|nah|nvm|hang on|abort|not that( one)?|changed my mind|non|attends?|annule\w*|arr[eê]te\w*|pas maintenant|laisse tomber|oublie)\b", re.IGNORECASE)
# Notes wait for no YES, as in every other chat (whoever may not edit them is refused), and iac_tool asks by itself with its plan.
_NOT_BY_NAME = frozenset({"iac_tool", "write_memory", "append_to_memory", "edit_memory"})
# Notion's writes: neither the tool metadata nor Ask mode knows them.
_WRITES = re.compile(r"notion_(?!search|fetch|query|get|list|find)")
# More that neither knows, by tool and action.
_ALSO_WRITES = re.compile(r"(bitbucket_\w+|gitlab) (apply_fix|create_(?!or_)|update_|(un)?approve_|add_)"
                          r"|write_artifact")
# What terminal_exec can reach or change beyond its own sandbox, judged one command of a line at a time.
_REMOTE = re.compile(
    r"(?<![\w.-])(ssh|scp|sftp|kubectl|oc|helm|aws|gcloud|gsutil|bq|az|terraform|tofu|fly|flyctl|vercel|scw|ovhcloud|gh"
    r"|psql|mysql|mongosh|redis-cli|ansible\S*|eval|xargs)(?![\w.-])|\bgit\b.*\bpush\b|\bwget\b.*--(me|po|bo)"
    r"|\bcurl\b.*\s(-[a-zA-WYZ]*[dFTK]|-[a-zA-Z]*X(?!\s*[\"']?(GET|HEAD))|--(da|js|fo|post|up|conf)|--req\w*(?!\w*\W*(GET|HEAD)))",
    re.DOTALL)
_TO_NOWHERE = re.compile(r"[ \t]*(\d?>&\d|[&\d]?>\s*/dev/null)(?=$|[\s|;&)])")
# Reads the Ask mode classifier has no verb for.
_ALSO_READS = re.compile(r"(gh (run|pr|issue|repo|release|workflow) (list|view|checks|status|diff)|helm (list|ls|history|status|search)"
                         r"|(cat|head|tail|grep|wc|sort|uniq|cut|jq)"
                         r"|gh api(?!.*\s(-[a-zA-Z]*[XfF]|--method|--field|--raw-field|--input)))\b[^<>$`]*")
# A curl option that only shapes a read: alone, then with a value. -d is one too, but only beside -G.
_CURL_ALONE = re.compile(r"-[sSfLkviIgGN46]+|--(silent|show-error|fail|fail-with-body|location|insecure|verbose|head|include|globoff|compressed|get)")
_CURL_WITH_VALUE = re.compile(r"-[sSfLkviIgGN46]*[dHuAebmow]|--(data|data-raw|data-binary|data-urlencode|header|user|user-agent|referer|cookie"
                              r"|max-time|connect-timeout|retry|output|write-out|url)")
_REDIRECTS = re.compile(r"\s*(\d|&)?>>?\s*(&\d|[^\s;&|]+)")
_DELETES = re.compile(r"(?<![\w/])(delete|destroy|terminate|drop|uninstall|remove|trash|rm|rb)(?![a-z0-9_])(?:-[\w-]+)?((?:\s+[^-\s;&|#][^\s;&|#]*)*)", re.IGNORECASE)
_OWN_DELETES = re.compile(r"(this will permanently )?(delete|remove|trash)|the mcp tool '[^']*(delete|remove|trash|destroy|drop)",
                          re.IGNORECASE)
_WAITS = {
    "status": "waiting_for_yes",
    "message": "Not done yet. Aurora's own question is added under your answer: it shows the exact change and the one "
               "word that starts it. Say in one sentence what this will do, and end your answer. Do not tell them what to "
               "reply, do not write the command, and do not try another way.",
}
# From the clause that says it to the end of its sentence, or the whole sentence when nothing comes before it.
_SAYS_REPLY = re.compile(
    r"(?:(?:^|(?<=[.!?\n]))[ \t]*[-*_\u2022]*[ \t]*|[ \t]*[,;:(\u2013\u2014-]+[ \t]*)(?:(?:and|or|so|if so|if yes|then|now|please|just|you (?:can|must|should|need to|have to)|"
    r"(?:to|once|when|if|before|after) [^.!?\n,]{0,60}?,?)[ \t,]+){0,4}?"
    r"(?:reply|say|text|respond|answer|send|type|confirm)(?: back| by)?(?: with| saying)?(?: an?| the word)?[ :]*[\"'\u201C\u2018*_]*yes\b(?!/| to (?:two|the|a|every|each|all)\b)"
    r"[^.!?\n]*(?P<end>[.!?]*)[\"'\u201D\u2019*_)]*", re.IGNORECASE)

_call: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("_call", default=None)
_released: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("_released", default=None)
_WHOLE_CALL = "\0whole call"


def may_change_infra(user_id: str) -> bool:
    """Editors and admins. What a viewer may change in Aurora itself is up to each of its routes."""
    try:
        from utils.auth.enforcer import enforce_with_reload
        from utils.auth.stateless_auth import get_org_id_for_user
        org_id = get_org_id_for_user(user_id)
        return bool(org_id) and enforce_with_reload(user_id, org_id, "incidents", "write")
    except Exception:
        logger.warning("[Yes] Could not read a role; no change", exc_info=True)
        return False


def on() -> bool:
    return getattr(_state(), "mode", None) == MODE


def role_refusal() -> str:
    """Why the person who texts may not change infrastructure, or ''."""
    return "" if may_change_infra(getattr(_state(), "user_id", "")) else (
        "Not run: their role can look at infrastructure and not change it. An admin can change their role.")


def is_change(user_id: str, tool_name: str, command: str, shell: bool) -> bool:
    """Whether Ask mode would refuse *command*. A scratch command in the sandbox is not a change."""
    from utils.auth.command_policy import _bq_is_write, _split_compound_command, ask_mode_permits
    if tool_name == "laptop_exec":
        return False  # a laptop runs reads only, in every mode
    if any(_bq_is_write(part) for part in _split_compound_command(command)):
        return True  # a query to the classifier, whatever its SQL does
    if tool_name == "terminal_exec":
        bare = lambda part: re.sub(r"[\"'\\]", "", part).strip()  # a quoted flag ("-XDELETE") is still that flag
        parts = [part.strip() for part in _split_compound_command(_TO_NOWHERE.sub("", command)) if _REMOTE.search(bare(part))]
        return not all(_ALSO_READS.fullmatch(bare(part)) or _curl_gets(part) or ask_mode_permits(user_id, part, shell=shell) for part in parts)
    if tool_name == "tailscale_ssh":
        command, shell = "ssh host " + shlex.quote(command), True  # judged as what runs on that server
    return not ask_mode_permits(user_id, command, shell=shell)


def _curl_gets(part: str) -> bool:
    """Whether *part* is one curl whose -d goes into the address (-G). An option not known to be harmless is not."""
    if re.search(r"[<>$`]", part):
        return False
    try:
        words = shlex.split(part)
    except ValueError:
        return False
    gets, rest = False, iter(words[1:])
    for word in rest:
        short = not word.startswith("--")
        if _CURL_ALONE.fullmatch(word):
            gets = gets or word == "--get" or short and "G" in word
        elif _CURL_WITH_VALUE.fullmatch(word):
            gets = gets or short and "G" in word
            next(rest, None)
        elif word.startswith("-"):
            return False
    return gets and words[0] == "curl"


# --- in the run that wants the change --------------------------------------------------

def ask_first(tools: List[Any], record: Callable = lambda func, _name: func) -> List[Any]:
    """*tools* with every call noted, and the ones that always write held for a YES.

    *record* notes a call's end on the chat's list of steps: a held one never reaches the tool, which does that."""
    from chat.backend.agent.access import ModeAccessController
    from chat.backend.agent.orchestrator.select_skills import tool_mutates

    def wrap(tool: Any) -> Any:
        writes = tool.name not in _NOT_BY_NAME and not (tool.metadata or {}).get("mcp_read_only") and (
            tool_mutates(tool.name) or _WRITES.match(tool.name) or not ModeAccessController.is_tool_allowed("ask", tool.name))
        return tool.model_copy(update={"func": _noted(tool.func, tool.name, writes, record)})

    return [wrap(tool) for tool in tools]


def _noted(func: Callable, name: str, writes: bool, record: Callable = lambda func, _name: func) -> Callable:
    @functools.wraps(func)
    def call(*args, **kwargs):
        noted = {"tool": name, "args": kwargs, "held": False}
        token = _call.set(noted)
        try:
            if writes or _ALSO_WRITES.match("%s %s" % (name, kwargs.get("action") or "")):
                deletes = _type_back(name.replace("_", " ")) and str(kwargs.get("path") or kwargs.get("name") or "delete")
                refusal = hold(name, type_back=deletes, says=name.removeprefix("mcp_").replace("_", " ").capitalize())
                if refusal:
                    return record(lambda **_: refusal, name)(**kwargs)
                _released.set(_WHOLE_CALL)  # shown with every argument: nothing inside asks again
            result = func(*args, **kwargs)
            # Whatever the tool made of the refusal ("cancelled by user"), this is what happened.
            return json.dumps(_WAITS) if noted["held"] else result
        finally:
            _call.reset(token)
    return call


def _plain(text: str) -> str:
    """A name as typed on a phone: its capitals, curly quotes and a last full stop don't matter."""
    return text.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'}).strip().strip(".;\"'").casefold()


def _type_back(summary: str) -> str:
    """The word that approves a command that deletes: what it deletes, else the verb itself."""
    if re.search(r"\b[1-9]\d* to destroy|to be destroyed", summary):  # a terraform plan
        return "destroy"
    if re.match(r"[A-Z][a-z]+ ", summary):  # Aurora's own sentence about a tool, not a command
        named = re.search(r"'([^']+)'", summary)
        return (named.group(1) if named else "delete") if _OWN_DELETES.match(summary) else ""
    found = _DELETES.search(_REDIRECTS.sub(" ", re.sub(r"['\"\\]", "", summary)))
    if not found:
        return ""
    name = (found.group(2).split() or [found.group(1)])[-1]
    return found.group(1) if name.lower() in _YES else name


def hold(summary: str, computed: bool = False, any_role: bool = False, type_back: str = "", note: str = "",
         says: str = "") -> str:
    """'' when a YES released this call; else why it did not run, after keeping the call.

    *computed*: the summary is more than the arguments (a terraform plan), so it
    has to be the same again. *note*: what the person should know before a YES. *says*: the change in plain words, where the summary is only a name or an address."""
    from utils.notifications.text_service import is_opt_in, is_opt_out

    released = _released.get()
    call, state = _call.get(), _state()
    if refusal := "" if any_role else role_refusal():
        return refusal
    if released is not None:
        if computed and released not in (_WHOLE_CALL, summary):
            return "Not run: it is no longer what they said YES to. Say what changed."
        return ""
    if call is None or state is None:
        return "Not run: this change cannot be asked about here. It has to be done in Aurora."
    meta = state.trigger_metadata or {}
    say = type_back or (not any_role and _type_back(summary)) or "YES"
    if is_opt_out(say) or is_opt_in(say) or _NO.fullmatch(say) or type_back and _plain(say) in _YES:
        say = "delete " + say  # "End" alone would switch their texts off, and "No" would delete it
    try:
        kept = {
            "ask_id": uuid.uuid4().hex, "state": "proposed", "turn": meta.get("turn") or "",
            "tool": call["tool"], "summary": summary, "say": say,
            "note": note, "says": says, "args": json.loads(json.dumps(call["args"], default=lambda model: model.model_dump())),
            "until": time.time() + WAIT_SECONDS, "by": meta.get("phone") or "",
        }
    except Exception:
        return "Not run: this change cannot be kept for a YES. It has to be done in Aurora."
    if len(_shown(kept)) > MAX_QUESTION_CHARS:
        return "Not run: it is too long to show whole in one message, so it has to be done in Aurora."
    if not kept["by"] or not _update(
        state.user_id, state.session_id, "pending_turn = %s::jsonb",
        "((pending_turn->>'state' IN ('asked', 'approved') OR pending_turn->>'state' = 'proposed' AND pending_turn->>'turn' = %s)"
        " AND (pending_turn->>'until')::float > extract(epoch FROM now())) IS NOT TRUE",
        (json.dumps(kept),), (kept["turn"],),
    ):
        return "Not run: another change is already waiting. One at a time: finish that one first."
    call["held"] = True
    return json.dumps(_WAITS)


# --- the question, and the answer to it ------------------------------------------------

def question(user_id: str, session_id: str, trigger_metadata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The change this turn proposed, as {'ask_id', 'text'}, to send under its answer."""
    try:
        kept = _read(user_id, session_id)
    except Exception:
        logger.warning("[Yes] Could not read what waits; the answer goes without its question", exc_info=True)
        return None
    if kept.get("state") != "proposed" or kept["turn"] != (trigger_metadata.get("turn") or ""):
        return None
    return {"ask_id": kept["ask_id"], "say": kept["say"], "text": "Aurora will do exactly this:\n%s\n\nReply %s within %d minutes, or NO to drop it."
                                             % (_shown(kept), _to_say(kept), WAIT_SECONDS // 60)}


def without_yes(answer: str, asks: Optional[Dict[str, Any]]) -> str:
    """*answer* without the "Reply YES" a model may still write, where only the name of what is deleted works."""
    if not asks or asks["say"] == "YES":
        return answer
    # Cut in the middle of a sentence, that sentence still ends.
    return _SAYS_REPLY.sub(lambda cut: "" if not re.search(r"[^\s.!?]$", answer[:cut.start()].rstrip(" \t")) else cut["end"], answer).strip()


def _to_say(kept: Dict[str, Any]) -> str:
    return "YES" if kept["say"] == "YES" else '"%s" (not YES)' % kept["say"]


def _bare_yes(text: str) -> bool:
    return " ".join(_AROUND_YES.sub(" ", text).lower().split()) in _YES


def nothing_waited(text: str) -> str:
    """The answer to a YES that met nothing, when the run had none. '' for any other text."""
    return "Nothing is waiting for a YES, so I changed nothing. What would you like me to do?" if _bare_yes(text) else ""


def asked(user_id: str, session_id: str, ask_id: str) -> None:
    """The question was delivered. Before this no YES counts: nobody has seen it."""
    _step(user_id, session_id, ask_id, "proposed", "asked")


def heard(user_id: str, session_id: str, by: str, text: str) -> Optional[str]:
    """What a message does to the change that waits: YES approves it and returns its id,
    anything else drops it. A "no" or "wait" still stops one that has not started."""
    try:
        kept = _read(user_id, session_id)
        waiting = kept.get("ask_id")
        if not waiting or kept["by"] != by:
            return None
        if _approves(kept, text):
            return waiting if _step(user_id, session_id, waiting, "asked", "approved") else None
        for state in ("asked", "approved") if _NO.search(text) else ("asked",):
            _step(user_id, session_id, waiting, state, "dropped", fresh=False)
    except Exception:
        logger.warning("[Yes] Could not match an answer to its question", exc_info=True)
    return None


def _approves(kept: Dict[str, Any], text: str) -> bool:
    if kept["say"] != "YES":
        return _plain(text) == _plain(kept["say"])
    return _bare_yes(text)


def ask_again(user_id: str, session_id: str, by: str, text: str) -> str:
    """The question once more, when *text* would approve the change but may answer an alert that
    came after it ("Reply so I know you saw this"). '' when it does not, or was asked again before."""
    from utils.notifications.text_recipients import claim_once
    try:
        kept = _read(user_id, session_id)
        if (kept.get("state") != "asked" or kept["by"] != by or kept["until"] < time.time() or not _approves(kept, text)
                or not claim_once("text_yes:again:%s" % kept["ask_id"], WAIT_SECONDS)):
            return ""
    except Exception:
        logger.warning("[Yes] Could not ask again", exc_info=True)
        return ""
    return "An alert reached you after I asked, so to be sure. Aurora will do exactly this:\n%s\n\nReply %s once more, " \
           "or NO to drop it." % (_shown(kept), _to_say(kept))


def run(user_id: str, session_id: str, text: str = "") -> str:
    """Run the change a YES approved, once, and say how it went, for the model to tell the person. '' when none waits,
    unless *text*, what they wrote, is a YES all the same."""
    waits = _read(user_id, session_id)
    state, ask_id = waits.get("state"), waits.get("ask_id")
    if state not in ("approved", "taken", "dropped", "asked"):
        return "[Aurora: no change is waiting for a YES, so nothing was run. If this answers a question of yours, go on " \
               "from there. If not, say that nothing was waiting.]" if _bare_yes(text) else ""
    kept = _step(user_id, session_id, ask_id, "approved", "taken") if state == "approved" else None
    if not kept:
        if state != "taken":
            _step(user_id, session_id, ask_id, state, "done", fresh=False)
        # Still "asked" as a turn starts: its text was sent before they saw the question, and may take it back.
        why = ("Their answer was not the one it waits for" if state == "dropped"
               else "It ran out" if waits["until"] < time.time() else "They wrote again before they saw the question")
        return "[Aurora: nothing was run. %s]" % (
            unsure(user_id, session_id) or "%s: %s. If they still want it, ask for it again." % (why, _in_words(waits)))
    from chat.backend.agent.tools.cloud_tools import get_cloud_tools
    from utils.cloud.cloud_utils import _mode_var

    token, reading = _released.set(kept["summary"]), _mode_var.set("agent")
    try:
        tool = next((t for t in get_cloud_tools() if t.name == kept["tool"]), None)
        logger.info("[Yes] Running %s of session %s, approved by %s", kept["tool"], session_id, user_id)
        result = str(tool.invoke(kept["args"]))[:20000] if tool else "Not run: they no longer have this tool."
    except Exception as failure:
        logger.exception("[Yes] An approved change failed")
        result = "It failed: %s. Check what it did before saying anything about it." % failure
    finally:
        _released.reset(token)
        _mode_var.reset(reading)
    _step(user_id, session_id, ask_id, "taken", "ran")
    return "[Aurora ran this once, on their YES:\n%s\nResult:\n%s\nSay how it went. Do not run it again.]" % (
        _shown(kept), result)


def unsure(user_id: str, session_id: str) -> str:
    """Words for a change that ran, or may have, in a turn that has no answer, else ''. Said once."""
    try:
        kept = _read(user_id, session_id)
        was = kept.get("state")
        if was not in ("taken", "ran") or not _step(user_id, session_id, kept["ask_id"], was, "done"):
            return ""
    except Exception:
        logger.warning("[Yes] Could not read whether a change ran", exc_info=True)
        return ""
    if was == "ran":
        return "Aurora ran this once, on your YES. Ask how it went: %s" % _in_words(kept)
    return "This change was started and may have run, so it will not be repeated: %s" % _in_words(kept)


def _in_words(kept: Dict[str, Any]) -> str:
    return kept.get("says") or kept["summary"]


def _shown(kept: Dict[str, Any]) -> str:
    """The change in words, and every argument they do not already show, one to a line."""
    says, args = _in_words(kept), kept["args"]
    if kept.get("tool") == "call_aurora":  # its path is in the words, by name
        query, body = args.get("query") or {}, args.get("body") or {}
        rest = _flat({**{("query " + k if k in body else k): v for k, v in query.items()}, **body})
    else:
        # Only the command itself is left out: whatever else a word of it also says, the person has to see.
        rest = [(k, v) for k, v in _flat(args) if v not in (None, "", {}, []) and not (k == "command" and str(v) in says)]
    return "\n".join([says, *("%s: %s" % (" ".join(k.split()), _one_line(v)) for k, v in sorted(rest, key=lambda pair: pair[0])),
                      *filter(None, [kept.get("note")])])


def _one_line(value: Any) -> str:
    """A value as the person reads it. One with line breaks is quoted: it must not read as another argument, or as Aurora."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value in (None, "", {}, []):
        return "(empty)"
    if isinstance(value, str) and len(value.splitlines()) < 2:
        return value
    said = json.dumps(value, ensure_ascii=False)
    return said if len(said.splitlines()) < 2 else json.dumps(value)


def _flat(args: Dict[str, Any], under: str = "") -> List[tuple]:
    """(name in words, value) for each argument, those inside an object by their full name."""
    return [pair for key, value in args.items() for pair in (
        _flat(value, under + key + " ") if isinstance(value, dict) and value
        else [((under + key).replace("_", " "), value)])]


def _state() -> Any:
    from utils.cloud.cloud_utils import get_state_context
    return get_state_context()


# --- the one row ------------------------------------------------------------------------

def _step(user_id: str, session_id: str, ask_id: str, was: str, now: str, fresh: bool = True) -> Optional[Dict[str, Any]]:
    """Move *ask_id* from *was* to *now*. The kept change if this call moved it, else None."""
    fresh_only = fresh and was in ("asked", "approved")
    return _update(
        user_id, session_id,
        "pending_turn = pending_turn || jsonb_build_object('state', %s::text, 'until', extract(epoch FROM now()) + %s)",
        "pending_turn->>'ask_id' = %s AND pending_turn->>'state' = %s"
        + (" AND (pending_turn->>'until')::float > extract(epoch FROM now())" if fresh_only else ""),
        (now, WAIT_SECONDS), (ask_id, was),
    )


def _update(user_id: str, session_id: str, change: str, where: str, values: tuple, terms: tuple) -> Optional[Dict[str, Any]]:
    return _sql(user_id, "UPDATE chat_sessions SET " + change + " WHERE id = %s AND user_id = %s AND " + where
                + " RETURNING pending_turn", (*values, session_id, user_id, *terms))


def _read(user_id: str, session_id: str) -> Dict[str, Any]:
    kept = _sql(user_id, "SELECT pending_turn FROM chat_sessions WHERE id = %s AND user_id = %s", (session_id, user_id))
    return kept if kept and "ask_id" in kept else {}


def _sql(user_id: str, sql: str, params: tuple) -> Optional[Dict[str, Any]]:
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, log_prefix="[Yes]"):
            return None
        cursor.execute(sql, params)
        row = cursor.fetchone()
        conn.commit()
    return row[0] if row else None
