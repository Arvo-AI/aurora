"""What each MCP token did: one row per tool call, for admins to read.

A row names the tool, its outcome and how long it took. Arguments and results
are never stored: they can hold incident text, queries or secrets.
Recording never fails a call. A call whose row cannot be written still runs.
"""

from __future__ import annotations

import contextvars
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger("aurora.mcp.activity")

OK, ERROR, REFUSED = "ok", "error", "refused"
RETENTION_DAYS = 90
_PRUNE_EVERY_SECONDS = 3600
DISPATCH_TOOL = "call_tool"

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


def tool_label(name: str, arguments: Optional[Dict[str, Any]]) -> str:
    """The dispatch tool is a door to many tools: name the one it opened."""
    if name == DISPATCH_TOOL and isinstance(arguments, dict):
        inner = arguments.get("name")
        if isinstance(inner, str) and inner:
            return f"{DISPATCH_TOOL}:{inner[:100]}"
    return name[:200]


async def run_recorded(
    call: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    name: str,
    arguments: Dict[str, Any],
    record: Callable[[str, str, int], Awaitable[None]],
) -> Any:
    """Run one tool call and record it, whatever its outcome."""
    holder = {"outcome": OK}
    reset = _outcome.set(holder)
    started = time.monotonic()
    try:
        return await call(name, arguments)
    except BaseException:
        holder["outcome"] = ERROR
        raise
    finally:
        _outcome.reset(reset)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            await record(tool_label(name, arguments), holder["outcome"], elapsed_ms)
        except Exception:
            logger.exception("could not record an MCP tool call")


def write_call(conn, digest: str, tool: str, outcome: str, duration_ms: int) -> None:
    """Store one call against the token with this digest, in that token's org.

    The token is looked up the way the server resolves it (an opt-in RLS
    policy), then the row is written under the token's own org.
    """
    with conn.cursor() as cur:
        cur.execute("SET LOCAL myapp.mcp_token_resolve = 'true'")
        cur.execute("SELECT id, org_id, user_id FROM mcp_tokens WHERE token = %s", (digest,))
        row = cur.fetchone()
        if not row or not row[1]:
            conn.rollback()
            return
        token_id, org_id, user_id = row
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
