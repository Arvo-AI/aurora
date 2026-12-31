"""Tier-3 dispatch — search_tools + call_tool for the long tail.

`search_tools(query, category?, connector?)` returns a small list of
matching entries (name, description, args). `call_tool(name, args)` invokes
the entry when it's in DISPATCH_ALLOWLIST, or an Aurora route by its method
and path. The security boundary is in Flask, not here: the route's own
permission check and utils/auth/mcp_access.route_refusal.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from .registry import (
    DISPATCH_ALLOWLIST,
    _get_cached_connector_status,
    dispatch_entry_visible,
    find_dispatch_entry,
    parse_and_cache_connector_status,
    search_dispatch_entries,
)
from utils.auth.mcp_access import READING_POST
from .activity import mark_refused
from .response import truncate_payload

logger = logging.getLogger(__name__)

ApiCall = Callable[..., Awaitable[Dict[str, Any]]]

_PATH_ARG_RE = re.compile(r"\{([a-zA-Z_]\w*)\}")

# Caps on search_tools input. Allowlist itself is small (~50 entries) so a
# huge limit is bounded in practice, but clamping rejects negative values
# (which would silently return [] from search_dispatch_entries) and prevents
# a hostile client from passing huge numbers that affect future scaling.
_MAX_SEARCH_LIMIT = 50


def _arg_schema(entry) -> List[Dict[str, Any]]:
    """Render a small per-arg schema for search_tools output."""
    out: List[Dict[str, Any]] = []
    for a in entry.path_args:
        out.append({"name": a, "in": "path", "required": True})
    for a in entry.body_keys:
        out.append({"name": a, "in": "body", "required": False})
    for a in getattr(entry, "query_keys", ()):
        out.append({"name": a, "in": "query", "required": False})
    return out


def _shape_entry(entry, callable_now: bool) -> Dict[str, Any]:
    return {
        "name": entry.name,
        "description": entry.description,
        "category": entry.category,
        "callable_now": callable_now,
        "enabling_skills": list(entry.enabling_skills),
        "args": _arg_schema(entry),
    }


def _build_path(entry, args: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Substitute path args. Returns (path, error) — exactly one is non-None."""
    path = entry.path
    for path_arg in entry.path_args:
        value = args.pop(path_arg, None)
        if value is None:
            return None, {"error": "missing_path_arg", "arg": path_arg, "tool": entry.name}
        path = path.replace("{" + path_arg + "}", quote(str(value), safe=""))
    leftover = _PATH_ARG_RE.findall(path)
    if leftover:
        return None, {"error": "unresolved_path_args", "args": leftover, "tool": entry.name}
    return path, None


_OPERATION = re.compile(r"(GET|POST|PUT|PATCH|DELETE) (/[^\s?#]*)")
_RULE_ARG = re.compile(r"<(?:(\w+):)?(\w+)>")


async def _call_operation(api_call: ApiCall, method: str, path: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Run an operation search_tools listed by its route. Flask decides whether this token may."""
    rule_args = _RULE_ARG.findall(path)
    missing = [name for _, name in rule_args if args.get(name) is None]
    if missing:
        mark_refused()
        return {"error": "missing_path_arg", "args": missing}
    path = _RULE_ARG.sub(
        lambda m: quote(str(args[m.group(2)]), safe="/" if m.group(1) == "path" else ""), path)
    # Fields given beside the path arguments, not under "body" or "query", still count.
    known = {name for _, name in rule_args} | {name for name in ("body", "query") if isinstance(args.get(name), dict)}
    where, loose = "query" if method == "GET" else "body", {k: v for k, v in args.items() if k not in known}
    if loose:
        args[where] = {**loose, **(args[where] if where in known else {})}
    sent = {name: args[name] for name in ("body", "query") if isinstance(args.get(name), dict)}
    return truncate_payload(await api_call(
        method, path, params=sent.get("query"), body=sent.get("body"), operation=True))


def _split_body_query(
    args: Dict[str, Any], body_keys
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    body: Dict[str, Any] = {}
    params: Dict[str, Any] = {}
    for k, v in args.items():
        if k in body_keys:
            body[k] = v
        else:
            params[k] = v
    return body, params


def _build_request_kwargs(
    method: str, body: Dict[str, Any], params: Dict[str, Any]
) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if method in ("POST", "PUT", "PATCH") and body:
        kwargs["body"] = body
    if params:
        kwargs["params"] = params
    return kwargs


def _do_search_tools(
    user_id: str,
    query: str,
    category: Optional[str],
    connector: Optional[str],
    limit: int,
) -> Dict[str, Any]:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, _MAX_SEARCH_LIMIT))

    # Pull the FULL ranked match set (no visibility filter, no premature
    # truncation), tag each with callable_now, then reorder visible-first and
    # only THEN apply the final limit. Truncating before the visibility
    # reorder could drop a callable entry that ranked just outside the window
    # in favour of non-visible ones. The allowlist is small so fetching all
    # matches is cheap. Non-visible entries are kept for discoverability
    # ("here's what exists, connect to use it").
    all_matches = search_dispatch_entries(
        query=query, category=category, connector=connector,
        user_id=None, limit=len(DISPATCH_ALLOWLIST),
    )
    annotated = [(e, dispatch_entry_visible(e, user_id)) for e in all_matches]
    ordered = (
        [(e, True) for e, v in annotated if v]
        + [(e, False) for e, v in annotated if not v]
    )[:limit]

    return truncate_payload(
        {
            "tools": [_shape_entry(e, c) for e, c in ordered],
            "total_matches": len(ordered),
            "hint": (
                "Aurora exposes many more tools than the few shown upfront — "
                "logs, metrics, deployments (Jenkins/CloudBees/Spinnaker), "
                "Jira, GitHub, Sentry, Grafana, postmortems, actions/automations, "
                "and DORA metrics (MTTR/MTTD/CFR). Search here before assuming a "
                "capability is missing. "
                "call_tool requires a tool whose `callable_now` is true; connect "
                "the integration in Aurora to enable the rest."
            ),
        },
        tool_name="search_tools",
    )


async def _do_call_tool(
    api_call: ApiCall, user_id: str, name: str, args: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    entry = find_dispatch_entry(name)
    operation = _OPERATION.fullmatch(name)
    if operation:
        return await _call_operation(api_call, *operation.groups(), dict(args or {}))
    if entry is None:
        mark_refused()
        return {
            "error": "tool_not_allowlisted",
            "name": name,
            "hint": "Use search_tools to discover callable tool names.",
        }
    if not dispatch_entry_visible(entry, user_id):
        mark_refused()
        return {
            "error": "not_connected",
            "name": name,
            "enabling_skills": list(entry.enabling_skills),
            "hint": "Connect at least one enabling integration in Aurora.",
        }

    args = dict(args or {})
    path, err = _build_path(entry, args)
    if err is not None:
        mark_refused()
        return err

    body, params = _split_body_query(args, entry.body_keys)
    method = entry.method.upper()
    kwargs = _build_request_kwargs(method, body, params)

    result = await api_call(method, path, **kwargs)
    return truncate_payload(result, tool_name=name)


def register_dispatch_tools(
    mcp,
    api_call: ApiCall,
    get_token: Callable[[], str],
    resolve_token: Callable[[str], Any],
) -> None:
    """Register search_tools and call_tool on the FastMCP instance."""

    def _user_id() -> str:
        token = get_token()
        user_id, _ = resolve_token(token)
        return user_id

    async def _ensure_connector_cache(user_id: str) -> None:
        """Populate connector cache from the backend if not already fresh."""
        if _get_cached_connector_status(user_id) is not None:
            return
        try:
            data = await api_call("GET", "/api/connectors/status")
            parse_and_cache_connector_status(user_id, data)
        except Exception:
            logger.exception("connector cache refresh failed in dispatch")

    @mcp.tool()
    async def search_tools(
        query: str = "",
        category: Optional[str] = None,
        connector: Optional[str] = None,
        limit: int = 10,
    ) -> Dict[str, Any]:
        """Discover the many tools Aurora exposes beyond the few shown upfront.
        Call this BEFORE assuming a capability is missing. Searchable families
        include logs, metrics,
        deployments (Jenkins/CloudBees/Spinnaker), Jira, GitHub, Sentry, Grafana,
        Bitbucket, Notion, Confluence/SharePoint runbooks, postmortems,
        actions/automations, and DORA metrics (MTTR/MTTD/CFR/incident frequency).
        Then invoke a result with call_tool.

        Args:
          query: free-text search over tool name and description, e.g.
            "infrastructure topology", "postmortem", "mttr dora", "rca tools
            steps", "recent deployments" (optional — tokenized, any word matches).
          category: filter to a category (e.g. "logs", "metrics", "cicd",
            "ticketing", "code", "monitoring", "alerts", "incidents").
          connector: filter to entries gated by a specific skill (e.g. "jira",
            "sentry", "grafana", "spinnaker").
          limit: max results (default 10).

        `operations` lists everything else this token's owner can do in Aurora,
        changes included: members, roles, settings, monitors, actions, memory. Each
        `name` is a route. Call it with call_tool(name, {<path args>, "body": {...},
        "query": {...}}). Its `body` and `query` lists name fields it reads; there can be more.
        One with `not_here` cannot be called: tell the user where it is done.

        Results that need a connector you haven't connected appear as "not
        connected" and won't be callable until you connect them in Aurora.
        """
        uid = _user_id()
        await _ensure_connector_cache(uid)
        found = _do_search_tools(uid, query, category, connector, limit)
        if query:
            routes = await api_call("GET", "/api/routes", params={"q": query})
            found["operations"] = routes.get("operations", [])
        return found

    @mcp.tool()
    async def call_tool(name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Invoke a long-tail tool returned by search_tools.

        Args:
          name: exact tool name from search_tools.
          args: keyword arguments. See the tool's `args` field in search_tools
                for the expected keys.

        An operation from search_tools is called by its route, e.g.
        call_tool("PATCH /api/incidents/<incident_id>", {"incident_id": "...",
        "body": {"status": "resolved"}}). It runs with the owner's own role and
        limits. Before one that changes something, tell the user what it will do.
        """
        uid = _user_id()
        await _ensure_connector_cache(uid)
        return await _do_call_tool(api_call, uid, name, args)

    @mcp.tool()
    async def read_tool(name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """call_tool for reads: the same names and args, and it refuses anything
        that is not a read. Use it whenever you only look."""
        entry = find_dispatch_entry(name)
        method, _, path = (f"{entry.method} {entry.path}" if entry else name).partition(" ")
        if not (entry or _OPERATION.fullmatch(name)) or method != "GET" and not (method == "POST" and READING_POST.search(path)):
            mark_refused()
            return {"error": "not_a_read", "name": name, "hint": "Use call_tool: this one can change something."}
        return await call_tool(name, args)
