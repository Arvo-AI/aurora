"""Signs that the cheap model has stopped making progress."""

from __future__ import annotations

import json
from typing import Any, Sequence

from langchain_core.messages import AIMessage, ToolMessage

REPEAT_LIMIT = 3
ERROR_STREAK = 4

_ERROR_PREFIXES = ("error", "traceback", "exception", "failed:")


# Errors the agent's own retry loop answers by running the attempt again.
_TRANSPORT_ERRORS = (
    "ReadError", "ConnectError", "Timeout", "RemoteProtocolError",
    "incomplete chunked read", "peer closed connection",
)


def is_transport_error(error: Exception) -> bool:
    text = f"{type(error).__name__}: {error}"
    return any(marker in text for marker in _TRANSPORT_ERRORS)


_LENGTH_STOPS = frozenset({"max_tokens", "length", "model_length"})


def cut_short(message: Any) -> bool:
    """True when the model stopped because it hit its output limit.

    Providers name it differently: ``stop_reason`` (Anthropic), ``stopReason``
    (Bedrock Converse), ``finish_reason`` (OpenAI ``length``, Google
    ``MAX_TOKENS``).
    """
    metadata = getattr(message, "response_metadata", None) or {}
    for key in ("stop_reason", "stopReason", "finish_reason"):
        if str(metadata.get(key) or "").lower() in _LENGTH_STOPS:
            return True
    return False


def message_text(content: Any) -> str:
    """Text of a message, skipping thinking, tool_use and image blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(p for p in parts if p)


def _call_key(call: Any) -> str:
    name = call.get("name") if isinstance(call, dict) else getattr(call, "name", "")
    args = call.get("args") if isinstance(call, dict) else getattr(call, "args", {})
    try:
        return f"{name}:{json.dumps(args, sort_keys=True, default=str)}"
    except (TypeError, ValueError):
        return f"{name}:{args!r}"


def tool_result_failed(message: ToolMessage) -> bool:
    if getattr(message, "status", None) == "error":
        return True
    head = message_text(message.content).lstrip()[:200].lower()
    if head.startswith(_ERROR_PREFIXES):
        return True
    compact = head.replace(" ", "")
    return '"success":false' in compact or '"status":"error"' in compact


def stuck_reason(messages: Sequence[Any]) -> str | None:
    """Why the gather phase should end now, or None to let it continue."""
    counts: dict[str, int] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                key = _call_key(call)
                counts[key] = counts.get(key, 0) + 1
                if counts[key] >= REPEAT_LIMIT:
                    return "repeated_tool_call"

    results = [m for m in messages if isinstance(m, ToolMessage)]
    tail = results[-ERROR_STREAK:]
    if len(tail) == ERROR_STREAK and all(tool_result_failed(m) for m in tail):
        return "tool_error_streak"
    return None
