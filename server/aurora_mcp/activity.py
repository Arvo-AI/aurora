"""What each MCP token did: one row per tool call, for admins to read.

A row names the tool, its outcome and how long it took. Arguments and results
are never stored: they can hold incident text, queries or secrets.
Recording never fails a call. A call whose row cannot be written still runs.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from .registry import find_dispatch_entry

logger = logging.getLogger("aurora.mcp.activity")

OK, ERROR, REFUSED = "ok", "error", "refused"
RETENTION_DAYS = 90
_PRUNE_EVERY_SECONDS = 3600
DISPATCH_TOOL = "call_tool"
# A tool name, as a caller might send one. Anything else is not stored: a
# name no tool has is caller text, and could be anything.
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_NOT_A_TOOL_NAME = "(not a tool name)"
_UNKNOWN_TOOL = "(unknown tool)"

# Set by a tool that turned the call down without raising (the dispatch
# allowlist answers with an error object, not an exception).
_outcome: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "mcp_call_outcome", default=None,
)
_last_prune: Dict[str, float] = {}


def mark_refused() -> None:
    holder = _outcome.get()
    if holder is not None:
        holder["outcome"] = REFUSED


def _safe_name(name: Any) -> str:
    return name if isinstance(name, str) and _TOOL_NAME.fullmatch(name) else _NOT_A_TOOL_NAME


def tool_label(name: str, arguments: Optional[Dict[str, Any]]) -> str:
    """The dispatch tool is a door to many tools: name the one it opened.

    Only a name on the dispatch allowlist is stored. Any other is caller text,
    which could hold anything, so it is recorded as an unknown tool.
    """
    if name == DISPATCH_TOOL and isinstance(arguments, dict) and arguments.get("name") is not None:
        inner = arguments["name"]
        known = isinstance(inner, str) and find_dispatch_entry(inner) is not None
        return f"{DISPATCH_TOOL}:{inner if known else _UNKNOWN_TOOL}"
    return _safe_name(name)


def _returned_error(result: Any) -> bool:
    """Tools report most failures by returning {"error": ...}, not by raising.

    FastMCP hands the result back as (content, structured), as structured
    data alone, or as one text block holding the JSON.
    """
    if getattr(result, "isError", False):
        return True
    if isinstance(result, tuple) and len(result) == 2:
        result = result[1]
    elif isinstance(result, list) and len(result) == 1 and getattr(result[0], "type", None) == "text":
        try:
            result = json.loads(result[0].text)
        except ValueError:
            return False
    if isinstance(result, dict) and set(result) == {"result"}:
        result = result["result"]
    return isinstance(result, dict) and "error" in result


async def run_recorded(
    call: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    name: str,
    arguments: Dict[str, Any],
    record: Callable[[str, str, int], None],
) -> Any:
    """Run one tool call and record it, whatever its outcome."""
    holder = {"outcome": OK}
    reset = _outcome.set(holder)
    started = time.monotonic()
    try:
        result = await call(name, arguments)
        if holder["outcome"] == OK and _returned_error(result):
            holder["outcome"] = ERROR
        return result
    except BaseException:
        holder["outcome"] = ERROR
        raise
    finally:
        _outcome.reset(reset)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            record(tool_label(name, arguments), holder["outcome"], elapsed_ms)
        except Exception:
            logger.exception("could not record an MCP tool call")


# The token a call was made with: (token id, org id, user id).
Caller = Tuple[int, str, str]


def identify(conn, digest: str) -> Optional[Caller]:
    """The live token with this digest, looked up as the server resolves tokens.

    Called before the tool runs, so a call made with a live token is recorded
    even if the token is revoked while it runs, and a dead or unknown token
    starts no recording at all.
    """
    with conn.cursor() as cur:
        cur.execute("SET LOCAL myapp.mcp_token_resolve = 'true'")
        cur.execute(
            "SELECT id, org_id, user_id FROM mcp_tokens WHERE token = %s AND status = 'active' "
            "AND (expires_at IS NULL OR expires_at > NOW())",
            (digest,),
        )
        row = cur.fetchone()
    conn.rollback()  # nothing was written
    return (row[0], row[1], row[2]) if row and row[1] else None


def write_call(conn, caller: Caller, tool: str, outcome: str, duration_ms: int) -> None:
    """Store one call against its token, under the token's own org."""
    token_id, org_id, user_id = caller
    with conn.cursor() as cur:
        # Never hold a connection the server needs to resolve tokens.
        cur.execute("SET LOCAL lock_timeout = '2s'")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SELECT set_config('myapp.current_org_id', %s, true)", (org_id,))
        cur.execute(
            "INSERT INTO mcp_token_calls (token_id, org_id, user_id, tool, outcome, duration_ms) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (token_id, org_id, user_id, tool, outcome, duration_ms),
        )
        now = time.monotonic()
        if now - _last_prune.get(org_id, -_PRUNE_EVERY_SECONDS) >= _PRUNE_EVERY_SECONDS:
            cur.execute(
                "DELETE FROM mcp_token_calls WHERE org_id = %s "
                "AND called_at < NOW() - make_interval(days => %s)",
                (org_id, RETENTION_DAYS),
            )
            _last_prune[org_id] = now
    conn.commit()
