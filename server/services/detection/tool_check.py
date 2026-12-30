"""A monitor check that calls one of Aurora's read tools instead of running a command.

Commands reach only clouds and clusters. Most of what a monitor watches is read
through a tool (Datadog, New Relic, Elastic, RabbitMQ, an incident platform), so
a check may also name a tool, its arguments and a JMESPath to the one value it
compares.

A tool can be a check only when it is marked read_only in the agent's tool
table (_TOOL_METADATA in select_skills.py): every call it can make is a read. A
tool added later is not a check until someone marks it there. The tool is still
taken from the tool set the monitor's own run gets, in Ask mode, so a connector
that is not connected, or not open to the monitor's owner, has no tool to call.

A customer's MCP tool is called through mcp_call_tool under the rules of that
run: it must be a read, and one that needs no person's yes.
"""
import json
from typing import Any, Dict, Optional, Tuple

import jmespath

from utils.jmespath_query import QueryFailed, search

MCP_TOOL = "mcp_call_tool"


def is_read(tool: str) -> bool:
    """Whether a check may call *tool*."""
    from chat.backend.agent.orchestrator.select_skills import is_read_only_tool
    return is_read_only_tool(tool)


# Aurora sets these on every tool call, and a tool takes them as given when passed. No tool's schema has
# them, so a call drops them, but a check must not depend on that: it would run as someone else.
_CONTEXT_ARGS = frozenset({"user_id", "session_id"})
_MAX_ARGS = 4000  # as a command
_MAX_PATH = 300
# Parsed, JSON takes several times its size in this process, the worker. A check reads one value,
# so an answer this large is the tool's arguments asking for too much.
_MAX_ANSWER = 2_000_000


def problem(tool: str, args: Any, path: str) -> str:
    """Why this tool check cannot be saved, or ''. Calls nothing."""
    if not is_read(tool):
        return ("%s cannot be a check: it is not one of Aurora's read-only tools "
                "(a tool that can also write, or a command runner, is not)" % tool)
    if not isinstance(args, dict):
        return "args must be an object"
    context = _CONTEXT_ARGS & set(args)
    if context:
        return "args must not set %s" % ", ".join(sorted(context))
    try:
        size = len(json.dumps(args))
    except (TypeError, ValueError):
        return "args must be plain JSON"
    if size > _MAX_ARGS:
        return "args must be at most %d characters as JSON" % _MAX_ARGS
    if len(path) > _MAX_PATH:
        return "path must be at most %d characters" % _MAX_PATH
    if path:
        try:
            jmespath.compile(path)
        except (RecursionError, TypeError, ValueError):  # JMESPathError is a ValueError
            return "path is not a JMESPath expression"
    return ""


def _json(text: str) -> Any:
    """*text* parsed as JSON, or None when it is not."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def _error_of(answer: Any) -> Optional[str]:
    """What a tool said went wrong, when its answer is one of the error shapes the tools use.

    A path would read past these and find nothing wrong: one account of several
    that failed, and results a tool dropped whole for their size.
    """
    if not isinstance(answer, dict):
        return None
    if answer.get("error") and not answer.get("success"):
        error = answer.get("message") if answer.get("error") is True else answer.get("error")
        # An MCP call's refusal names its kind in error and says why in detail.
        detail = answer.get("detail")
        return str(error or "the tool failed") + (": %s" % detail if isinstance(detail, str) and detail else "")
    accounts = answer.get("results_by_account")
    for account, result in (accounts.items() if isinstance(accounts, dict) else ()):
        error = _error_of(result)
        if error:
            return "%s: %s" % (account, error)
    if answer.get("truncated_all"):
        return "the tool's results were too large and were left out: narrow its args"
    # Set when the platform left fields out, which the path would read as empty.
    partial = answer.get("partial")
    return partial if isinstance(partial, str) else None


def reading(raw: Any, path: str) -> Tuple[str, str]:
    """(what the assertion is checked against, '') or ('', why the answer cannot be read).

    With a path, the tool's JSON answer is searched with it: a list it selects
    becomes one line per item, so `lines` counts the items.
    """
    if not isinstance(raw, str):
        raw = json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw or "")
    if len(raw) > _MAX_ANSWER:
        return "", "the tool's answer is over %d characters: narrow its args" % _MAX_ANSWER
    answer = _json(raw)
    error = _error_of(answer)
    if error:
        return "", error
    if not path:
        return raw, ""
    if answer is None:
        return "", "the tool's answer is not JSON, so path cannot be applied"
    try:
        found = search(path, False, answer)
    except QueryFailed as failed:
        return "", "path could not be applied: %s" % failed
    value = _json(found)
    if isinstance(value, list):
        return "\n".join(_line(item) for item in value), ""
    return (value if isinstance(value, str) else found).strip(), ""


def _line(item: Any) -> str:
    """One item of a selected list as one line that `lines` counts: an empty or multi-line string stays one."""
    if isinstance(item, str) and item.strip() and "\n" not in item and "\r" not in item:
        return item
    return json.dumps(item)


def describe(check: Dict[str, Any]) -> str:
    """The check as one line: what it calls, with what, and the value it reads."""
    shown = "%s %s" % (check["tool"], json.dumps(check.get("args") or {}, sort_keys=True))
    return shown + (" | path %s" % check["path"] if check.get("path") else "")
