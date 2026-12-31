"""What each MCP token did: one row per tool call or resource read, for admins to read.

A row names the tool, its outcome and how long it took. Arguments and results
are never stored: they can hold incident text, queries or secrets.
Recording never fails a call. A call whose row cannot be written still runs.
The call limit is stricter: a call whose token cannot be looked up does not run.
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from utils.auth.service_tokens import MCP_TOKEN_STATE_SQL

from .registry import find_dispatch_entry

logger = logging.getLogger("aurora.mcp.activity")

# LIMITED: the token was over its call limit. At most one such row a minute per
# token, however many calls were turned away, so a flood leaves few rows.
OK, ERROR, REFUSED, LIMITED = "ok", "error", "refused", "limited"
DISPATCH_TOOLS = ("call_tool", "read_tool")
# A name no tool has is caller text and could be anything: never stored.
_UNKNOWN_TOOL = "(unknown tool)"

# Set by a tool that turned the call down without raising (the dispatch
# allowlist answers with an error object, not an exception).
_outcome: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "mcp_call_outcome", default=None,
)


def mark_refused() -> None:
    holder = _outcome.get()
    if holder is not None:
        holder["outcome"] = REFUSED


def note_operation(response: Any) -> None:
    """Record a plain Aurora route by the pattern Flask matched, never by the address the caller typed."""
    holder = _outcome.get()
    if holder is not None:
        holder["operation"] = response.headers.get("X-Aurora-Operation", _UNKNOWN_TOOL)
        if response.status_code >= 400:
            holder["outcome"] = REFUSED if response.status_code in (401, 403) else ERROR


def tool_label(name: str, arguments: Optional[Dict[str, Any]]) -> str:
    """The dispatch tool is a door to many tools: name the one it opened.

    ``name`` is a registered tool (the server records nothing else). Of the
    names the dispatcher is asked for, only one on its allowlist is stored.
    """
    if name in DISPATCH_TOOLS and isinstance(arguments, dict) and arguments.get("name") is not None:
        inner = arguments["name"]
        known = isinstance(inner, str) and find_dispatch_entry(inner) is not None
        return f"{name}:{inner if known else _UNKNOWN_TOOL}"
    return name


def _returned_error(result: Any) -> bool:
    """Tools report most failures by returning {"error": ...}, not by raising.

    FastMCP hands the result back as (content, structured), as structured
    data alone, or as one text block holding the JSON.
    """
    if getattr(result, "isError", False):
        return True
    if isinstance(result, tuple) and len(result) == 2:
        result = result[1]
    elif isinstance(result, list) and len(result) == 1:
        # A text block from a tool, or the contents of a resource read.
        text = result[0].text if getattr(result[0], "type", None) == "text" else getattr(result[0], "content", None)
        if not isinstance(text, str):
            return False
        try:
            result = json.loads(text)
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
            record(holder.get("operation") or tool_label(name, arguments), holder["outcome"], elapsed_ms)
        except Exception:
            logger.exception("could not record an MCP tool call")


def _bound_waits(cur) -> None:
    """Never hold for long a connection the server needs to resolve tokens."""
    cur.execute("SET LOCAL lock_timeout = '2s'")
    cur.execute("SET LOCAL statement_timeout = '5s'")


# How many tool calls and resource reads one token may make. This bounds what a
# token, or whoever has copied it, can cost the server, and how many rows it can
# leave here (at most PER_DAY a day). Counted per MCP server process.
PER_MINUTE = 120
PER_DAY = 5000
_WINDOWS = ((60, PER_MINUTE), (86400, PER_DAY))


class RateLimited(Exception):
    """A token went over its call limit. The message says when to retry."""


class TokenCheckFailed(Exception):
    """The token could not be looked up, so its call limit cannot be applied."""

    def __init__(self) -> None:
        super().__init__("Aurora could not check this token's call limit just now. Try again in a few seconds.")


class CallLimiter:
    """Fixed windows per token: a minute and a day, each with its own limit."""

    def __init__(self, windows=_WINDOWS, clock: Callable[[], float] = time.monotonic):
        self._windows = windows
        self._clock = clock
        self._counts: Dict[Tuple[int, int], Tuple[float, int]] = {}  # (token, window) -> (start, calls)

    def check(self, token_id: int) -> None:
        """Count one call, or raise RateLimited if any window is full."""
        now = self._clock()
        current = []
        full = []  # (wait, seconds, limit) for each window with no calls left
        for seconds, limit in self._windows:
            start, calls = self._counts.get((token_id, seconds), (now, 0))
            if now - start >= seconds:
                start, calls = now, 0
            if calls >= limit:
                full.append((max(1, math.ceil(start + seconds - now)), seconds, limit))
            current.append((seconds, start, calls))
        if full:
            # The longest wait: retrying when the minute resets is no use if the day is full too.
            wait, seconds, limit = max(full)
            raise RateLimited(
                f"This token has made {limit} calls in the last "
                f"{'minute' if seconds == 60 else 'day'}. Try again in {wait} seconds."
            )
        for seconds, start, calls in current:
            self._counts[(token_id, seconds)] = (start, calls + 1)
        if len(self._counts) > 20000:
            self._forget_ended(now)

    def _forget_ended(self, now: float) -> None:
        ended = [key for key, (start, _calls) in self._counts.items() if now - start >= key[1]]
        for key in ended:
            del self._counts[key]


# The token a call was made with: (token id, org id, user id).
Caller = Tuple[int, str, str]


def identify(conn, digest: str) -> Optional[Caller]:
    """The live token with this digest, looked up as the server resolves tokens.

    Called before the tool runs, so a call made with a live token is recorded
    even if the token is revoked while it runs, and a dead or unknown token
    starts no recording at all.
    """
    with conn.cursor() as cur:
        _bound_waits(cur)
        cur.execute("SET LOCAL myapp.mcp_token_resolve = 'true'")
        cur.execute(
            "SELECT t.id, t.org_id, t.user_id FROM mcp_tokens t "
            f"WHERE t.token = %s AND ({MCP_TOKEN_STATE_SQL}) = 'active' "
            "AND EXISTS (SELECT 1 FROM users u WHERE u.id = t.user_id AND u.org_id = t.org_id)",
            (digest,),
        )
        row = cur.fetchone()
    conn.rollback()  # nothing was written
    return (row[0], row[1], row[2]) if row and row[1] else None


def write_call(conn, caller: Caller, tool: str, outcome: str, duration_ms: Optional[int],
               called_at: Optional[datetime] = None) -> None:
    """Store one call against its token, under the token's own org.

    ``called_at`` is when the call ended; the write may run a little later.
    """
    token_id, org_id, user_id = caller
    with conn.cursor() as cur:
        _bound_waits(cur)
        cur.execute("SELECT set_config('myapp.current_org_id', %s, true)", (org_id,))
        cur.execute(
            "INSERT INTO mcp_token_calls (token_id, org_id, user_id, tool, outcome, duration_ms, called_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))",
            (token_id, org_id, user_id, tool, outcome, duration_ms, called_at),
        )
    conn.commit()

