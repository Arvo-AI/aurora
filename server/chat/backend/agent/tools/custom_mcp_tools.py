"""Agent access to customer-registered MCP servers, via two dispatcher tools.

Separate from ``mcp_tools.py`` on purpose: that module builds tools for the
three built-in servers and drops anything it does not recognise, and its tool
classification is a denylist tuned to those servers' naming. Customer servers
need the inverted rule (read-prefix allowlist) and must never be silently
dropped.

Only ``mcp_list_tools`` and ``mcp_call_tool`` are registered with the agent,
whatever the user has connected. One StructuredTool per remote tool meant every
name, description and JSON schema entered the prompt on every turn, so three
servers with 150 tools each cost ~160k tokens before the user typed anything.
Same shape as ``get_connected_clusters`` then ``kubectl``: discover, then call.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from chat.backend.agent.access.mode_access_controller import ModeAccessController
from chat.backend.agent.utils.tool_output_cap import cap_tool_output
from connectors.mcp_connector.client import MCPAuthError, MCPConnectionError, call
from connectors.mcp_connector.entra import LinkStatus, is_entra, user_tokens
from connectors.mcp_connector.store import (
    find_server,
    is_read_tool,
    qualified_tool_name,
    servers_for_user,
    slugify_label,
    tool_mode,
    update_auth,
)
from utils.auth.connector_access import may_use, nobody_is_behind, pinned_asker
from utils.auth import waiting_yes
from utils.auth.command_gate import gate_action
from utils.cloud.cloud_utils import get_state_context, get_user_context
from utils.log_sanitizer import sanitize
from utils.security.output_redaction import redact
from utils.security.tool_output_redaction import redact_tool_output

logger = logging.getLogger(__name__)

# Discovery response caps. A server can expose hundreds of tools; returning all
# of them with full JSON Schemas would move the context blowup from the prompt
# into the tool result. Schemas are 80% of a listing's bytes (25 Linear tools:
# 30KB of 38KB), so listings carry a compact arg summary and the full schema is
# only ever returned for a single named tool.
DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 100
LIST_DESCRIPTION_CHARS = 200


# Background trigger sources where a person started the run, so it may use that
# person's own Entra token. Any other source, including an unknown one, has no person.
HUMAN_TRIGGER_SOURCES = frozenset({
    "chat",
    "chat_messages_route",  # a message a person sent in the chat UI, run in the background
    "slack", "slack_button",
    "teams",
    "google_chat", "google_chat_button",
    "text",
    "incident_chat",
})

# How long one remote call may take before the agent is told it timed out.
CALL_TIMEOUT_SECONDS = 60
# How long the worker thread is given to finish cancelling a timed-out call.
CANCEL_GRACE_SECONDS = 5
FAILURE_NOTE = "The call failed. This is not an empty result."
TIMEOUT_NOTE = (
    "The outcome is unknown. This is not an empty result. Before repeating a call "
    "that changes something, check whether the first one took effect."
)

# A failed call reports one short line. Remote servers word their own errors,
# so the cap also bounds how much unvetted text a failure can put in context.
ERROR_DETAIL_CHARS = 300
MIN_SCRUBBED_VALUE_CHARS = 6
SECRET_AUTH_KEYS = frozenset({"token", "access_token", "refresh_token", "client_secret"})
_URL_USERINFO = re.compile(r"(https?://)[^\s/@'\"]+@")
_URL_QUERY = re.compile(r"(?<=[\w/.\-])\?[^\s'\"]+")


class McpListToolsArgs(BaseModel):
    server: Optional[str] = Field(
        default=None, description="Server label from a bare call. Omit for the server list."
    )
    tool: Optional[str] = Field(
        default=None, description="Tool name, to get its full input schema before calling it."
    )
    query: Optional[str] = Field(
        default=None, description="Substring to match against tool names and descriptions."
    )
    limit: int = Field(default=DEFAULT_LIST_LIMIT, description="Max tools to return (1-100).")


class McpCallToolArgs(BaseModel):
    server: str = Field(description="Server label exactly as mcp_list_tools returned it.")
    tool: str = Field(description="Tool name exactly as mcp_list_tools returned it.")
    arguments: Optional[Dict[str, Any]] = Field(
        default=None, description="Arguments matching the tool's inputSchema."
    )


def is_mcp_connected(user_id: str) -> bool:
    """True when the org has at least one registered MCP server.

    Resolved by name from the ``mcp`` SKILL.md frontmatter, not called directly.
    """
    return bool(servers_for_user(user_id))


def _tool_allowed(
    server: Dict[str, Any], tool: Dict[str, Any], is_background: bool, is_pr_review: bool
) -> bool:
    """Whether this tool may be offered to the agent in the current context.

    ``allow`` runs anywhere. ``confirm`` runs only in foreground chat, where
    ``gate_action`` can ask a human; in background there is nobody to approve,
    so it is withheld rather than offered and then denied mid-investigation.
    """
    if tool_mode(server, tool) == "allow":
        return True
    return not (is_background or is_pr_review)


def _summarize(label: str, tool_name: str, kwargs: Dict[str, Any]) -> str:
    """Human-readable confirmation prompt for a write tool."""
    try:
        args = json.dumps(kwargs, sort_keys=True, default=str)[:500]
    except Exception:
        args = "(unserializable arguments)"
    return (
        f"The MCP tool '{tool_name}' on your '{label}' server will run with "
        f"arguments: {args}\n\n"
        "Aurora cannot verify what a third-party tool changes.\n\n"
    )


def _notify(send: Optional[Callable], what: str, public_name: str, *args: Any) -> None:
    """Send one UI notification. Best-effort: it must never fail the tool call."""
    if not send:
        return
    try:
        send(public_name, *args)
    except Exception as exc:
        logger.warning("Failed to send %s for %s: %s", what, public_name, exc)


def _scrub_error_text(exc: BaseException, auth: Optional[Dict[str, Any]]) -> str:
    """One short line of exception text that is safe to log and to show the agent.

    Transport errors quote the request URL, and a remote server chooses its own
    error wording, so the text is not trusted: stored credential values, URL
    userinfo and query strings are removed, the output redaction rules are
    applied, and the result is capped.
    """
    text = " ".join(str(exc).split()) or type(exc).__name__
    # A secret is removed whatever its length. Other stored values (a header
    # name, a client id) are removed only when long enough not to shred the text.
    stored = {
        value for key, value in (auth or {}).items()
        if key != "type" and isinstance(value, str) and value
        and (key in SECRET_AUTH_KEYS or len(value) >= MIN_SCRUBBED_VALUE_CHARS)
    }
    for value in sorted(stored, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    text = _URL_USERINFO.sub(r"\1", text)
    text = _URL_QUERY.sub("", text)
    text, _findings = redact(text)
    return text[:ERROR_DETAIL_CHARS]


def _describe_failure(exc: BaseException, auth: Optional[Dict[str, Any]]) -> tuple:
    """Classify a failed call as ``(kind, detail)`` for the agent."""
    scrubbed = _scrub_error_text(exc, auth)
    if isinstance(exc, MCPAuthError):
        return "auth", f"The server did not accept the stored credentials. {scrubbed}"
    if isinstance(exc, MCPConnectionError):
        return "connection", f"The server could not be reached or the MCP handshake failed. {scrubbed}"
    if isinstance(exc, TimeoutError):
        return "timeout", (
            f"The server did not answer within {CALL_TIMEOUT_SECONDS} seconds and the request "
            "was cancelled. The server may still have completed the call."
        )
    return "error", f"The call could not be made. {scrubbed}"


def _redact_output(public_name: str, text: str, user_id: str) -> str:
    """Apply output redaction to a tool result, with the session for the audit event."""
    context = get_user_context()
    session_id = context.get("session_id")
    return redact_tool_output(public_name, text, user_id, session_id)


def _persist_refresh(user_id: str, label: str, new_auth: Dict[str, Any]) -> None:
    """Store a rotated OAuth token so the next call does not refresh again.

    Best-effort: the tool call already succeeded with the new token, so a
    storage failure must not fail the call. It only costs another refresh.
    """
    try:
        update_auth(user_id, label, new_auth)
    except Exception as exc:
        logger.warning(
            "[MCP] Could not persist refreshed token for '%s': %s",
            sanitize(label), sanitize(exc),
        )


def _auth_after_approval(link: Any, server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Bearer auth with a token current for exactly ``link``, or None when the
    link changed or its token cannot be had (see ``UserTokens.current_token``)."""
    token = user_tokens.current_token(link, server["entra_server"])
    return None if token is None else {"type": "bearer", "token": token}


def _failure_payload(kind: str, label: str, tool_name: str, detail: str) -> str:
    """The JSON the agent sees for a call that failed."""
    return json.dumps({
        "error": "mcp_call_failed",
        "kind": kind,
        "server": label,
        "tool": tool_name,
        "detail": detail,
        "note": TIMEOUT_NOTE if kind == "timeout" else FAILURE_NOTE,
    })


def _make_wrapper(
    server: Dict[str, Any],
    tool_name: str,
    public_name: str,
    needs_gate: bool,
    user_id: str,
    send_tool_start: Optional[Callable] = None,
    send_tool_completion: Optional[Callable] = None,
    send_tool_error: Optional[Callable] = None,
    run_async_in_thread: Optional[Callable] = None,
) -> Callable[..., str]:
    """Build the sync callable LangChain invokes for one remote MCP tool."""
    label = server["label"]
    url, auth, transport = server["url"], server.get("auth"), server.get("transport", "streamable_http")
    # Set on a per-user (Entra) server: the link, or the app, its token belongs to.
    link = server.get("entra_link")

    persist_refresh = functools.partial(_persist_refresh, user_id, label)

    def _approved(kwargs: Dict[str, Any]) -> bool:
        """Ask the user. ``public_name`` is built from the server's label and
        tool name, which the person registering the server and the server itself
        choose, so it must not be matched against the org's pre-approvals for
        built-in tools.
        """
        return gate_action(
            user_id=get_user_context().get("user_id"),
            tool_name=public_name,
            summary=_summarize(label, tool_name, kwargs),
            allow_org_preapproval=False,
        ).allowed

    def _invoke(args: Dict[str, Any], call_auth: Optional[Dict[str, Any]]) -> Any:
        async def _bounded() -> Any:
            # The deadline is enforced inside the event loop so that a timeout
            # cancels the call and closes its connection. Timing out only the
            # thread would report a failure while the request was still open.
            return await asyncio.wait_for(
                call(url, call_auth, transport, tool_name, args, on_refresh=persist_refresh),
                timeout=CALL_TIMEOUT_SECONDS,
            )

        if run_async_in_thread:
            # raise_errors: the helper otherwise reports every failure as an
            # empty list, which reads to the agent as "the tool found nothing".
            # The thread's own timeout is only a backstop for a cancellation
            # that does not finish.
            return run_async_in_thread(
                _bounded(), timeout=CALL_TIMEOUT_SECONDS + CANCEL_GRACE_SECONDS, raise_errors=True,
            )
        return asyncio.run(_bounded())

    def wrapper(**kwargs: Any) -> str:
        signature = f"{public_name}_{json.dumps(kwargs, sort_keys=True, default=str)}"
        tool_call_id = f"{public_name}_{hashlib.sha256(signature.encode()).hexdigest()[:16]}"
        _notify(send_tool_start, "start notification", public_name, kwargs, tool_call_id)

        if needs_gate and not _approved(kwargs):
            message = f"MCP tool {tool_name} was not approved."
            _notify(send_tool_completion, "cancellation", public_name, message, "cancelled", tool_call_id)
            return message

        call_auth = auth
        try:
            if needs_gate and link is not None:
                # The token was taken before the user was asked. While they decided it
                # may have expired, or the link may have been revoked or replaced.
                call_auth = _auth_after_approval(link, server)
                if call_auth is None:
                    message = (
                        f"MCP tool {tool_name} was not called: the account link for "
                        f"'{label}' changed while waiting for approval."
                    )
                    _notify(send_tool_completion, "cancellation", public_name, message, "cancelled", tool_call_id)
                    return message
            result = _invoke({k: v for k, v in kwargs.items() if v is not None}, call_auth)
        except Exception as exc:
            kind, detail = _describe_failure(exc, call_auth)
            logger.warning(
                "[MCP] Call to %s failed (%s, %s): %s",
                sanitize(public_name), kind, type(exc).__name__, sanitize(detail),
            )
            _notify(send_tool_error, "error", public_name, detail, tool_call_id)
            return _failure_payload(kind, label, tool_name, detail)

        if link is not None:
            user_tokens.mark_used(link)

        # Redact before capping, so the summariser and its truncating fallback
        # only ever see the redacted copy, and a result of any size is covered.
        text = _redact_output(public_name, str(result), user_id)
        text = cap_tool_output(text, public_name)
        _notify(send_tool_completion, "completion", public_name, text, "completed", tool_call_id)
        return text

    return wrapper


def _call_tool(
    user_id: str,
    server_label: str,
    tool: str,
    arguments: Optional[Dict[str, Any]],
    is_background: bool,
    is_pr_review: bool,
    mode: Optional[str],
    send_tool_start: Optional[Callable] = None,
    send_tool_completion: Optional[Callable] = None,
    send_tool_error: Optional[Callable] = None,
    run_async_in_thread: Optional[Callable] = None,
) -> str:
    """Resolve a (server, tool) pair and invoke it, or refuse with a reason.

    This is the security boundary. When each remote tool was its own
    StructuredTool, a tool the user had disabled simply was not built and the
    model could not name it. The model can now name anything, so every one of
    those rules is re-checked here. ``_visible`` is the same function discovery
    uses, so "not listed" and "not callable" cannot drift apart.

    Refusals are returned, not raised: the agent reads the reason and adapts,
    where an exception would surface as an opaque tool failure.
    """
    target = slugify_label(server_label)
    # Resolve the named server only: a per-user server costs a token and a
    # listing, and an unrelated one must not delay or fail this call.
    pairs = _visible(user_id, is_background, is_pr_review, mode, only=target)

    match = next((p for p in pairs if p[0]["label"] == target and p[1]["name"] == tool), None)
    if match is None:
        # Restricted servers are absent from _visible. Say so before the
        # unknown-tool path, which would invite the agent to retry.
        stored = find_server(user_id, target)
        if stored is not None and not may_use(user_id, f"mcp:{stored['label']}"):
            return json.dumps({
                "error": "not_permitted",
                "detail": f"The '{stored['label']}' connector is not available to this role.",
            })
        # Distinguish "does not exist" from "exists but is not available to you
        # right now" -- otherwise the agent retries a tool that will never work.
        for s in _servers(user_id, is_background, only=target):
            found = next((t for t in s.get("tools") or [] if t.get("name") == tool), None)
            if found is None:
                continue
            # Same order as _visible: background/PR drops confirm tools first,
            # then Ask mode drops writes.
            if not _tool_allowed(s, found, is_background, is_pr_review):
                return json.dumps({
                    "error": "needs_confirmation_unavailable",
                    "detail": (
                        f"'{tool}' requires user confirmation and nobody can approve it "
                        "during an automated investigation. Report the intended action instead."
                    ),
                })
            if ModeAccessController.is_read_only_mode(mode) and not is_read_tool(found):
                return json.dumps({
                    "error": "read_only_mode",
                    "detail": f"'{tool}' writes, and Ask mode is read-only. Switch to Agent mode.",
                })
        known = sorted({s["label"] for s, _ in _visible(user_id, is_background, is_pr_review, mode)})
        return json.dumps({
            "error": "unknown_tool",
            "detail": f"No tool '{tool}' on server '{server_label}'.",
            "known_servers": known,
            "hint": "Use mcp_list_tools(server=...) for exact names.",
        })

    srv, tool_def = match
    args = dict(arguments or {})

    # The per-tool args_schema that LangChain used to validate against is gone,
    # so catch a missing required key here. Cheaper and clearer than letting the
    # remote server answer 400 with its own wording.
    required = (tool_def.get("inputSchema") or {}).get("required")
    if not isinstance(required, list) or not all(isinstance(k, str) for k in required):
        required = []
    missing = [k for k in required if k not in args]
    if missing:
        return json.dumps({
            "error": "missing_arguments",
            "missing": missing,
            "inputSchema": tool_def.get("inputSchema") or {},
        })

    return _make_wrapper(
        srv,
        tool,
        qualified_tool_name(srv["label"], tool),
        needs_gate=tool_mode(srv, tool_def) == "confirm" or (waiting_yes.on() and not is_read_tool(tool_def)),
        user_id=user_id,
        send_tool_start=send_tool_start,
        send_tool_completion=send_tool_completion,
        send_tool_error=send_tool_error,
        run_async_in_thread=run_async_in_thread,
    )(**args)


def _person_started(is_background: bool) -> bool:
    """Foreground chat is a person; a background run is one only when its trigger source says so."""
    if not is_background:
        return True
    if nobody_is_behind():
        return False  # the investigation such a run opens says "chat", and would use its owner's link
    state = get_state_context()
    return getattr(state, "trigger_source", None) in HUMAN_TRIGGER_SOURCES


def _servers(
    user_id: str, is_background: bool, only: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Every server as this run calls it, or only the one labelled ``only``.

    A per-user (Entra) server carries the token of the person who started the run and the
    tools it lists for them, and is left out until they link it. A run no person started
    uses the Entra app's own token instead, and the server is left out unless that token
    carries an app role. A run of Aurora's that a person is behind (pinned_asker) is that
    person's here too: their own link or nothing, never the app's token, which reads more
    than they may.
    """
    asker = pinned_asker()
    person = _person_started(is_background)
    out: List[Dict[str, Any]] = []
    for server in servers_for_user(user_id):
        if only is not None and server["label"] != only:
            continue
        if is_entra(server.get("auth")):
            server = (
                user_tokens.as_user(asker or user_id, server)
                if asker or person
                else user_tokens.as_app(user_id, server)
            )
        if server:
            out.append(server)
    return out


def _visible(
    user_id: str, is_background: bool, is_pr_review: bool, mode: Optional[str] = None,
    only: Optional[str] = None,
) -> List[tuple]:
    """Every (server, tool) pair the agent may use right now.

    One source of truth for both discovery and invocation. If these diverged,
    ``mcp_list_tools`` would advertise tools ``mcp_call_tool`` then refuses --
    the agent would retry, burn turns, and report a capability that is not real.
    """
    out: List[tuple] = []
    for server in _servers(user_id, is_background, only):
        for tool_def in server.get("tools") or []:
            if not tool_def.get("name"):
                continue
            if not _tool_allowed(server, tool_def, is_background, is_pr_review):
                continue
            # Ask mode is read-only. Previously enforced by name in
            # ModeAccessController.filter_tools, which cannot see individual
            # tools now that only the two dispatchers are registered.
            if ModeAccessController.is_read_only_mode(mode) and not is_read_tool(tool_def):
                continue
            out.append((server, tool_def))
    return out


def _matches(tool_def: Dict[str, Any], query: str) -> bool:
    """Substring match on name and description."""
    q = query.lower()
    return q in tool_def.get("name", "").lower() or q in (tool_def.get("description") or "").lower()


def _arg_summary(tool_def: Dict[str, Any]) -> List[str]:
    """Argument names with types and required markers, instead of raw JSON Schema.

    Full schemas dominate a listing: 25 Linear tools cost 38KB, of which 30KB
    was inputSchema. That recreated inside a tool result the same blowup this
    indirection removes from the prompt. The agent gets the full schema from
    ``mcp_list_tools(server=, tool=)`` or from the missing_arguments error.
    """
    schema = tool_def.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out: List[str] = []
    for name, spec in properties.items():
        kind = (spec or {}).get("type") or "any"
        out.append(f"{name}:{kind}{'' if name in required else '?'}")
    return out


def _shape(server: Dict[str, Any], tool_def: Dict[str, Any]) -> Dict[str, Any]:
    """One tool as it appears in a listing: compact, with '?' marking optional."""
    description = (tool_def.get("description") or "").strip()
    return {
        "server": server["label"],
        "tool": tool_def["name"],
        # Enough to choose a tool; the detail view carries the rest.
        "description": description[:LIST_DESCRIPTION_CHARS],
        "needs_confirmation": tool_mode(server, tool_def) == "confirm",
        "args": _arg_summary(tool_def),
    }


def _list_tools(
    user_id: str, is_background: bool, is_pr_review: bool, mode: Optional[str],
    server: Optional[str] = None, tool: Optional[str] = None,
    query: Optional[str] = None, limit: int = DEFAULT_LIST_LIMIT,
) -> str:
    """Discovery, narrowing in three steps so no step returns an unbounded blob.

    Bare: labels and counts only -- deliberately NOT tool names. Ten servers
    with 150 tools each would otherwise return 1500 names and recreate the
    context blowup this indirection exists to prevent.

    ``query`` without ``server`` searches across every server. ``tool`` returns
    the full description and JSON Schema for that one tool; listings carry a
    compact arg summary instead.
    """
    try:
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_LIST_LIMIT

    pairs = _visible(user_id, is_background, is_pr_review, mode)
    # The same person as _servers resolves the link of.
    asker = pinned_asker()
    person = bool(asker) or _person_started(is_background)
    unlinked = [
        s["label"] for s in servers_for_user(user_id)
        if person and is_entra(s.get("auth"))
        and user_tokens.link_status(asker or user_id, s) != LinkStatus.LINKED
    ]
    # Without this the agent cannot tell "no such server" from "connect your account first".
    not_connected = {"not_connected": unlinked, "hint": "The user can connect their account under "
                     "Connectors > Custom MCP Servers."} if unlinked else {}
    if not pairs:
        return json.dumps({"servers": [], "message": "No MCP servers are registered.", **not_connected})

    if server:
        target = slugify_label(server)
        pairs = [(s, t) for s, t in pairs if s["label"] == target]
        if not pairs:
            stored = find_server(user_id, target)
            # Same refusal as a call, so listing a locked server does not look like a typo.
            if stored is not None and not may_use(user_id, f"mcp:{stored['label']}"):
                return json.dumps({
                    "error": "not_permitted",
                    "detail": f"The '{stored['label']}' connector is not available to this role.",
                })
            known = sorted({s["label"] for s, _ in _visible(user_id, is_background, is_pr_review, mode)})
            return json.dumps({"error": f"Unknown MCP server '{server}'", "known_servers": known})

    # One named tool: the only place a full JSON Schema is returned, since it is
    # bounded to a single tool and is exactly what building a call needs.
    if tool:
        match = next((p for p in pairs if p[1]["name"] == tool), None)
        if match is None:
            return json.dumps({
                "error": f"No tool '{tool}'" + (f" on '{server}'" if server else ""),
                "hint": "Use mcp_list_tools(server=...) for exact names.",
            })
        srv, tool_def = match
        return json.dumps({
            "server": srv["label"],
            "tool": tool_def["name"],
            "description": (tool_def.get("description") or "").strip(),
            "needs_confirmation": tool_mode(srv, tool_def) == "confirm",
            "inputSchema": tool_def.get("inputSchema") or {},
        })

    if query:
        pairs = [(s, t) for s, t in pairs if _matches(t, query)]

    # Neither filter given: the server index, with counts but no tool names.
    if not server and not query:
        counts: Dict[str, int] = {}
        for s, _ in pairs:
            counts[s["label"]] = counts.get(s["label"], 0) + 1
        return json.dumps({
            "servers": [{"server": label, "tool_count": n} for label, n in sorted(counts.items())],
            **not_connected,
            "next_step": (
                "Call mcp_list_tools(server=...) to see one server's tools, or "
                "mcp_list_tools(query=...) to search across all of them."
            ),
        })

    total = len(pairs)
    return json.dumps({
        "tools": [_shape(s, t) for s, t in pairs[:limit]],
        "returned": min(total, limit),
        "total_matches": total,
        "args_legend": "name:type, '?' means optional. Use tool= for the full schema.",
        **({"hint": f"{total} matches; showing {limit}. Narrow with query= or raise limit."}
           if total > limit else {}),
    })


def get_custom_mcp_tools(
    user_id: str,
    is_background: bool = False,
    is_pr_review: bool = False,
    mode: Optional[str] = None,
    tool_capture: Any = None,
    send_tool_start: Optional[Callable] = None,
    send_tool_completion: Optional[Callable] = None,
    send_tool_error: Optional[Callable] = None,
    run_async_in_thread: Optional[Callable] = None,
    wrap_func_with_capture: Optional[Callable] = None,
) -> List[StructuredTool]:
    """Two tools that reach every registered MCP tool, however many there are.

    Registering one StructuredTool per remote tool put every name, description
    and JSON schema into the prompt on every turn: three servers with 150 tools
    each cost ~160k tokens. These two cost a fixed ~400 and read the same Vault
    cache on demand.

    The price is that the model can now name any string, so every rule that used
    to be enforced by *not building* a tool is enforced by refusing the call --
    see ``_call_tool``.
    """
    visible = servers_for_user(user_id)
    if not visible:
        return []

    def _list(server: Optional[str] = None, tool: Optional[str] = None,
              query: Optional[str] = None, limit: int = DEFAULT_LIST_LIMIT, **_: Any) -> str:
        return _list_tools(
            user_id, is_background, is_pr_review, mode,
            server=server, tool=tool, query=query, limit=limit,
        )

    def _call(server: str, tool: str, arguments: Optional[Dict[str, Any]] = None, **_: Any) -> str:
        return _call_tool(
            user_id, server, tool, arguments,
            is_background=is_background, is_pr_review=is_pr_review, mode=mode,
            send_tool_start=send_tool_start,
            send_tool_completion=send_tool_completion,
            send_tool_error=send_tool_error,
            run_async_in_thread=run_async_in_thread,
        )

    if tool_capture and wrap_func_with_capture:
        _list = wrap_func_with_capture(_list, "mcp_list_tools")
        _call = wrap_func_with_capture(_call, "mcp_call_tool")

    labels = ", ".join(s["label"] for s in visible)
    # metadata keeps both tools past ModeAccessController's blanket `mcp_` block;
    # Ask mode is then enforced per tool inside _visible/_call_tool.
    return [
        StructuredTool.from_function(
            func=_list,
            name="mcp_list_tools",
            description=(
                f"Discover tools on your organisation's MCP servers ({labels}). "
                "No arguments gives the server list and tool counts; server= lists "
                "one server's tools; query= searches across all servers; "
                "server= with tool= gives one tool's full input schema. "
                "Then use mcp_call_tool."
            ),
            args_schema=McpListToolsArgs,
            metadata={"mcp_read_only": True},
        ),
        StructuredTool.from_function(
            func=_call,
            name="mcp_call_tool",
            description=(
                "Invoke a tool found via mcp_list_tools. Pass the exact server and "
                "tool names it returned, plus arguments matching that tool's "
                "inputSchema. Write tools ask the user for confirmation."
            ),
            args_schema=McpCallToolArgs,
            metadata={"mcp_read_only": True},
        ),
    ]

