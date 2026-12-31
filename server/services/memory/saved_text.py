"""What a personal-memory tool call leaves behind once it has run.

A note's text passes through the tool call: in its arguments on a write, in
its result on a read. The model needs both for the turn. A saved chat, the
saved model context, a recorded tool step and a log line outlive the turn and
are read by other people (whoever may audit chats, whoever reads the logs or
the database), so each of them keeps only that the call was made.

A call is a personal-memory call when a memory tool is called with category
"personal": personal notes are returned only for that category. Its result
says what it is in its own first characters (``marked``), so a result is
recognised wherever it ends up, whichever call it has been paired with.
The mark is believed only from a memory tool, or where the tool that wrote
the text is not known: any other tool writes its own output, mark included,
and could use it to stay out of the saved chat or past the size limit. The
tool is the one that produced the text, which after a cancelled turn is not
always the call the text is saved under.
"""

import json
from typing import Any, Dict, List

from services.memory import ALL_CATEGORIES

PERSONAL_CATEGORY = "personal"
MEMORY_TOOLS = frozenset({
    "list_memories", "read_memory", "write_memory", "append_to_memory",
    "edit_memory", "grep_memories", "rename_memory", "delete_memory",
})
_NOT_KEPT = (
    "What it sent and returned is not kept with the saved chat. "
    "The notes are under Activity, on the Memory tab, and Aurora reads them again when it needs them."
)
# Called with no category, these two read the organization's memory only.
_CATEGORY_OPTIONAL = frozenset({"list_memories", "grep_memories"})
_SAVED_INPUT = {"category": PERSONAL_CATEGORY}
_MARK = {"memory": PERSONAL_CATEGORY}
_MARK_TEXT = json.dumps(_MARK)[:-1]
# Where a provider's message keeps a call's arguments: whole, as text, or as streamed.
_ARGUMENT_KEYS = ("input", "args", "arguments", "partial_json")
_STATUSES = frozenset({"already_exists", "no_match", "ambiguous", "not_found", "error"})


def _is_memory_tool(name: Any) -> bool:
    """Whether this names a memory tool. What is asked is whatever sits under
    "name" in a message, and inside another tool's arguments that can be a
    dict or a list."""
    return isinstance(name, str) and name in MEMORY_TOOLS


def _call_id_of(node: Dict, inherited: Any) -> Any:
    """The call id a piece of a message carries, else the one around it. An
    "id" inside a tool's arguments can hold anything; a call's id is text."""
    for key in ("call_id", "id"):
        if isinstance(node.get(key), (str, int)) and node[key]:
            return node[key]
    return inherited


def marked(result: str) -> str:
    """A personal tool's JSON result with the mark as its first field, where
    it is still found after the text has been cut short."""
    return json.dumps({**_MARK, **json.loads(result)}, ensure_ascii=False)


def is_personal_result(output: Any, tool_name: Any = None) -> bool:
    """Whether this is what a personal-memory tool returned: its text, or a
    message's content blocks holding it. ``tool_name`` is the tool that produced
    the output, where that is known: another tool's output is never one."""
    if tool_name is not None and not _is_memory_tool(tool_name):
        return False
    if isinstance(output, list):
        return any(
            is_personal_result(block.get("text") if isinstance(block, dict) else block, tool_name)
            for block in output
        )
    return isinstance(output, str) and output.lstrip().startswith(_MARK_TEXT)


def is_personal(tool_name: Any, tool_input: Any) -> bool:
    """Whether this is a memory tool called for personal memory. ``tool_input``
    is the arguments as a dict, their JSON text, or the tool wrappers'
    ``{"args": ..., "kwargs": {...}}``. Only a call that names one of the
    organization's categories is the organization's. Arguments that cannot be
    read, a category the tool would refuse (a misspelt 'Personal' still carries
    the note) and a call with no category all count as personal: nothing says
    they are not. Listing and searching take no category when they mean the
    organization's memory, and return none of a person's notes then."""
    if not _is_memory_tool(tool_name):
        return False
    if isinstance(tool_input, str) and tool_input.strip():
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return True
    if not isinstance(tool_input, dict):
        tool_input = {}
    categories = [tool_input.get("category")]
    if not categories[0] and set(tool_input) <= {"args", "kwargs"}:
        # The wrappers' shape, and nothing else: beside real arguments these
        # two keys are extras the tool drops, and must not decide.
        nested, positional = tool_input.get("kwargs"), tool_input.get("args")
        categories = [
            nested.get("category") if isinstance(nested, dict) else None,
            # The category is every memory tool's first argument but the search's.
            positional[0] if isinstance(positional, list) and positional and tool_name != "grep_memories" else None,
        ]
    given = [category for category in categories if category]
    if not given:
        return tool_name not in _CATEGORY_OPTIONAL
    return any(category not in ALL_CATEGORIES for category in given)


def saved_input(tool_name: Any, tool_input: Any) -> Any:
    """The arguments to save or log: for a personal-memory call, its category only."""
    return dict(_SAVED_INPUT) if is_personal(tool_name, tool_input) else tool_input


def _outcome(result: Any) -> str:
    """How a personal call ended, in the tools' own few words."""
    if not isinstance(result, dict):
        return "Personal memory: this call ran."
    status = result.get("status", "error" if "error" in result else "ok")
    if status == "ok":
        return "Personal memory: this call succeeded."
    # A status is one of the tools' own words; anything else is not repeated.
    known = status if isinstance(status, str) and status in _STATUSES else "error"
    return f"Personal memory: this call did not go through ({known.replace('_', ' ')})."


def withheld_output(output: Any = None) -> str:
    """The line saved in place of a personal call's result: whether the call
    worked, and nothing of the note. The model reads it on the next turn, and
    must not take a save that worked for one that did not. The line is itself
    marked, and saving it again leaves it as it is."""
    if isinstance(output, list):
        output = next((b.get("text") for b in output if isinstance(b, dict) and is_personal_result(b.get("text"))), None)
    outcome = "Personal memory: this call's result is not known here."
    if is_personal_result(output):
        try:
            result = json.loads(output)
        except ValueError:
            result = None
        if isinstance(result, dict) and result.get("status") == "withheld":
            return output
        outcome = _outcome(result)
    return json.dumps({**_MARK, "status": "withheld", "message": f"{outcome} {_NOT_KEPT}"})


def saved_output(tool_name: Any, tool_input: Any, output: Any, produced_by: Any = None) -> Any:
    """The result to save: for a personal-memory call or result, a line saying
    it is withheld. ``produced_by`` is the tool the output came from, where the
    caller knows it apart from the call it is saved under."""
    if is_personal(tool_name, tool_input) or is_personal_result(output, produced_by):
        return withheld_output(output)
    return output


def _calls(node: Any, found: Dict, call_id: Any = None) -> None:
    """Every copy of every memory tool call's arguments in a piece of a
    serialized message, by call id, in whatever shape a provider keeps a call:
    a call is anything that names a memory tool and carries arguments."""
    if isinstance(node, list):
        for item in node:
            _calls(item, found, call_id)
    if not isinstance(node, dict):
        return
    call_id = _call_id_of(node, call_id)
    for key, value in node.items():
        # A call's arguments are its own: what they hold is not another call.
        if key not in _ARGUMENT_KEYS:
            _calls(value, found, call_id)
    if _is_memory_tool(node.get("name")):
        found.setdefault(call_id, []).extend(
            (node["name"], node[key]) for key in _ARGUMENT_KEYS if key in node
        )


def _personal_calls(messages: Any) -> Dict:
    """Whether each memory tool call among the messages is a personal one. A
    provider keeps a call more than once (the arguments as streamed text
    beside an empty dict, and again in the parsed list), so a copy that holds
    nothing decides only when no copy of the call holds anything."""
    found: Dict = {}
    _calls(messages, found)
    return {
        call_id: any(
            is_personal(name, copy)
            for name, copy in ([held for held in copies if held[1] not in ({}, "", None)] or copies[:1])
        )
        for call_id, copies in found.items()
    }


def _saved(node: Any, seen: Dict, call_id: Any = None) -> Any:
    """A piece of a serialized message with every copy of a personal call's
    arguments withheld. ``seen`` is ``_personal_calls`` of the same messages."""
    if isinstance(node, list):
        return [_saved(item, seen, call_id) for item in node]
    if not isinstance(node, dict):
        return node
    call_id = _call_id_of(node, call_id)
    node = {key: value if key in _ARGUMENT_KEYS else _saved(value, seen, call_id) for key, value in node.items()}
    if _is_memory_tool(node.get("name")) and seen.get(call_id):
        for key in _ARGUMENT_KEYS:
            if key in node:
                node[key] = json.dumps(_SAVED_INPUT) if isinstance(node[key], str) else dict(_SAVED_INPUT)
    return node


def saved_history(messages: List[Dict]) -> List[Dict]:
    """Serialized model messages as they are stored: every copy of a personal
    call's arguments and every personal result withheld. A result is known by
    its own text, by its call, and failing both by its tool: a memory tool's
    result whose call is not among the messages is withheld too. The messages
    the model is working with are not changed."""
    seen = _personal_calls(messages)
    saved = _saved(messages, seen)
    for message in saved:
        # A tool's result only: what a person or the model wrote is theirs,
        # also when it quotes a withheld line.
        if not isinstance(message, dict) or not (message.get("role") == "tool" or "tool_call_id" in message):
            continue
        call_id = _call_id_of({"id": message.get("tool_call_id")}, None)
        if is_personal_result(message.get("content"), message.get("name")) or (
            call_id is not None and seen.get(call_id, _is_memory_tool(message.get("name")))
        ):
            message["content"] = withheld_output(message.get("content"))
    return saved
