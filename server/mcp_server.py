"""
Aurora MCP Server — bootstrap + middleware + identity proxy.

Tool/resource/prompt definitions live in the `server/mcp/` package; this
file just wires the FastMCP instance, owns the bearer-token middleware,
and provides the shared `_api(method, path, ...)` helper that forwards
user identity (resolved from the MCP token) to the Flask backend.

Runs as a streamable-http server on port 8811 (default).
"""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import functools
import json
import logging
import os
import time
from datetime import datetime, timezone
from utils.auth.service_tokens import MCP_TOKEN_STATE_SQL, token_digest
from utils.auth.internal_service import read_account_state, required_account_step
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import unquote

import httpx
import psycopg2
import psycopg2.pool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from utils.auth.internal_key import require_internal_secret

logger = logging.getLogger("aurora.mcp")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

API_BASE = os.environ.get("BACKEND_URL", "http://aurora-server:5080")
_INTERNAL_SECRET = require_internal_secret()

_current_bearer_token: contextvars.ContextVar[str] = contextvars.ContextVar("_current_bearer_token")


class BearerTokenMiddleware:
    """ASGI middleware that extracts Bearer token and stores it in a ContextVar."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                token = _current_bearer_token.set(auth[7:])
                try:
                    await self.app(scope, receive, send)
                finally:
                    _current_bearer_token.reset(token)
                return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Token resolution (only direct DB access in this server)
# ---------------------------------------------------------------------------

_pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None
_last_used_cache: Dict[str, float] = {}

# Throttle last-used writes by digest. Authorization is checked on each request.
_TOKEN_CACHE_MAX = 1024


def _prune_token_caches() -> None:
    if len(_last_used_cache) > _TOKEN_CACHE_MAX:
        cutoff = sorted(_last_used_cache.items(), key=lambda kv: kv[1])
        for tok, _ in cutoff[: len(cutoff) // 2]:
            _last_used_cache.pop(tok, None)


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is None or _pool.closed:
        _pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=10,
            host=os.environ["POSTGRES_HOST"],
            port=os.environ.get("POSTGRES_PORT", "5432"),
            dbname=os.environ["POSTGRES_DB"],
            user=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            sslmode=os.environ.get("POSTGRES_SSLMODE", "prefer") or None,
            sslrootcert=os.environ.get("POSTGRES_SSLROOTCERT") or None,
            connect_timeout=5,
        )
    return _pool


def _shutdown_pool() -> None:
    if _pool is not None and not _pool.closed:
        _pool.closeall()


atexit.register(_shutdown_pool)


def _resolve_token_access(token: str) -> Tuple[str, str, str]:
    """Look up an MCP API token and return (user_id, org_id, access).

    A token acts as the user who created it: every call is forwarded with that
    user's identity, so the Flask API applies their current role. ``access`` is
    'full' or 'read_only'; read-only is capped at the viewer role by the API.
    A token whose owner has been removed from the org does not resolve.

    """
    now = time.monotonic()
    digest = token_digest(token)
    pool = _get_pool()
    conn = pool.getconn()
    ok = False
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL myapp.mcp_token_resolve = 'true'")
            cur.execute(
                "SELECT t.user_id, t.org_id, t.access FROM mcp_tokens t "
                f"WHERE t.token = %s AND ({MCP_TOKEN_STATE_SQL}) = 'active' "
                "AND EXISTS (SELECT 1 FROM users u "
                "WHERE u.id = t.user_id AND u.org_id = t.org_id)",
                (digest,),
            )

            row = cur.fetchone()
            if not row:
                raise ValueError("Invalid, expired, or revoked MCP token")
            member = read_account_state(cur, row[0])
            if not member or member[0] != row[1] or required_account_step(member):
                raise ValueError("Account setup required")
            if now - _last_used_cache.get(digest, 0) > 60:
                cur.execute("UPDATE mcp_tokens SET last_used_at = NOW() WHERE token = %s", (digest,))
                _last_used_cache[digest] = now
        conn.commit()
        ok = True
        access = row[2] or "full"
        _prune_token_caches()
        return row[0], row[1], access
    finally:
        if not ok:
            conn.rollback()
        pool.putconn(conn, close=not ok)


def _resolve_token(token: str) -> Tuple[str, str]:
    """Look up an MCP API token and return (user_id, org_id)."""
    user_id, org_id, _access = _resolve_token_access(token)
    return user_id, org_id


def _get_token() -> str:
    """Extract token from the Bearer header (via ContextVar set by middleware)."""
    try:
        return _current_bearer_token.get()
    except LookupError:
        raise ValueError("No MCP token provided. Send a Bearer token in the Authorization header.")


_http_client: Optional[httpx.AsyncClient] = None


def _shutdown_http_client() -> None:
    """Close the shared httpx.AsyncClient on process exit.

    We schedule .aclose() on a fresh event loop because atexit handlers run
    after the main loop is gone. Best-effort — swallow failures so shutdown
    doesn't block on a half-torn-down runtime.
    """
    client = _http_client
    if client is None or client.is_closed:
        return
    try:
        asyncio.run(client.aclose())
    except Exception:
        logger.debug("error closing shared httpx client at exit", exc_info=True)


atexit.register(_shutdown_http_client)


def _get_http_client() -> httpx.AsyncClient:
    """Lazily build a long-lived httpx client with keepalive pooling.

    Reusing the client across requests preserves the TCP/TLS connection to
    aurora-server, which matters in tight poll loops.
    """
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            base_url=API_BASE,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            # Outer safety net per request. Tighter per-call deadlines are enforced
            # via `async with asyncio.timeout(N)` at call sites (15s polls, 60s RCA).
            timeout=httpx.Timeout(60.0),
        )
    return _http_client


async def _send(
    method: str, path: str, *, params: Any = None, body: Any = None, client: str = "mcp", upload: Optional[tuple] = None,
) -> httpx.Response:
    """Send a request to the Aurora Flask API with identity from the MCP token.

    Default request timeout is 30s (configured on the shared httpx client).
    Callers that need a different deadline wrap with `async with asyncio.timeout(N)`.
    """
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(f"Path must be a relative path starting with /: {path}")
    # Defense-in-depth: httpx.URL collapses `..` segments, so an unencoded
    # path traversal would escape the intended prefix even though the path
    # "starts with /". Callers must URL-encode user input (see
    # urllib.parse.quote in tools_gated/dispatch); reject anything whose
    # *decoded* form still resolves to a parent segment so mixed encodings
    # like `/.%2e/admin` or `/%2e./admin` can't slip through a single
    # missed call site.
    decoded = unquote(path)
    if any(seg == ".." for seg in decoded.split("/")):
        raise ValueError("Path contains parent-directory segments")
    token = _get_token()
    user_id, org_id, access = _resolve_token_access(token)
    # X-Aurora-Client lets the API apply the owner's connector limits (role
    # and team), the way chat and Slack already do.
    headers = {"X-User-ID": user_id, "X-Org-ID": org_id, "X-Aurora-Client": client}
    if access != "full":
        # Anything but an explicit 'full' is treated as read-only.
        headers["X-Aurora-Access-Cap"] = "read_only"
    if _INTERNAL_SECRET:
        headers["X-Internal-Secret"] = _INTERNAL_SECRET
    if upload:  # (bytes, content type), passed on as they came
        headers["Content-Type"] = upload[1]
    return await _get_http_client().request(
        method, path, params=params, json=body, content=upload and upload[0], headers=headers,
    )


async def _api(
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    operation: bool = False,
) -> Dict[str, Any]:
    """The JSON a route answers. ``operation``: a refusal comes back as the web app would show it."""
    resp = await _send(method, path, params=params, body=body)
    if operation:
        note_operation(resp)
        if resp.status_code >= 400:
            detail = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
            return {"error": detail or "failed", "status_code": resp.status_code}
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        try:
            detail: Any = exc.response.json()
        except (ValueError, httpx.ResponseNotRead):
            detail = exc.response.text[:500]
        # Full upstream body stays in the server log; the proxy error
        # surfaced to the MCP client carries only the status code so
        # accidental leakage from any upstream route can't escape here.
        logger.warning(
            "Aurora API %s %s returned %s: %s",
            method, path, code, detail,
        )
        raise ValueError(f"Aurora API returned status {code}") from exc
    # 204 No Content (e.g. DELETE) and other empty bodies have no JSON to parse;
    # resp.json() would raise. Return a small ack so the MCP client sees success.
    if resp.status_code == 204 or not resp.content:
        return {"status": "ok", "status_code": resp.status_code}
    return resp.json()


# ---------------------------------------------------------------------------
# FastMCP instance
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "Aurora",
    instructions=(
        "Aurora is an AI-powered cloud operations platform. For a factual lookup, "
        "use a direct tool, not chat: incidents (list_incidents/get_incident), "
        "infrastructure context & service graph/blast radius "
        "(get_infrastructure_context/list_services/service_impact), RCA findings "
        "(incident_findings/incident_finding_detail), incident alerts "
        "(incident_list_alerts). For metrics (MTTR/DORA), postmortems, runbooks, "
        "deployments, logs, or anything not shown upfront, call `search_tools` to "
        "find the direct tool before assuming it's missing. Use `trigger_rca` to "
        "start a new investigation from a problem description. It is NOT for "
        "questions about the Aurora product itself (how the app works, its "
        "features, UI, settings) — answer those from your own knowledge. "
        "Invoke discovered tools via call_tool."
    ),
    host="0.0.0.0",  # Bind all interfaces; auth is enforced via Bearer token
    stateless_http=True,
    json_response=True,
)


# ---------------------------------------------------------------------------
# Wire tools / resources / prompts from the server/mcp/ package
# ---------------------------------------------------------------------------

from aurora_mcp.tools_always_on import register_tier1_tools  # noqa: E402
from aurora_mcp.tools_gated import register_tier2_tools  # noqa: E402
from aurora_mcp.dispatch import register_dispatch_tools  # noqa: E402
from aurora_mcp.resources import register_resources  # noqa: E402
from aurora_mcp.prompts import register_prompts  # noqa: E402

register_tier1_tools(mcp, _api)
register_tier2_tools(mcp, _api, _get_token, _resolve_token)
register_dispatch_tools(mcp, _api, _get_token, _resolve_token)
register_resources(mcp, _api, _get_token, _resolve_token)
register_prompts(mcp)


# ---------------------------------------------------------------------------
# Per-request tool-list filtering — hides Tier-2 tools the user can't use.
#
# In stateless_http=True FastMCP can't push notifications/tools/list_changed,
# but we can still re-register the lowlevel ListToolsRequest handler to filter
# on every request. The bearer token is set by BearerTokenMiddleware before
# list_tools fires.
#
# Reassigning `mcp.list_tools` is NOT enough: FastMCP's _setup_handlers() runs
# in __init__ and captures the bound method at registration time via
# `self._mcp_server.list_tools()(self.list_tools)`. The dispatcher invokes
# the captured method, not whatever later replaces the attribute. We re-call
# that decorator here so request_handlers[ListToolsRequest] points at the
# filtered version.
# ---------------------------------------------------------------------------

from aurora_mcp.registry import (  # noqa: E402
    TIER2_TOOLS,
    _get_cached_connector_status,
    gated_tool_visible,
    parse_and_cache_connector_status,
    set_access_level_resolver,
)


def _current_access_level() -> str:
    """Access level of the token on this request, for the connector cache key."""
    try:
        return _resolve_token_access(_current_bearer_token.get())[2]
    except Exception:
        # No usable token: never share an entry with a full token.
        return "read_only"


set_access_level_resolver(_current_access_level)

_GATED_NAMES = {spec.name: spec for spec in TIER2_TOOLS}
_DESTROYS = {"call_tool", "chat_with_aurora"}
_CHANGES = _DESTROYS | {"trigger_rca"}
_original_list_tools = mcp.list_tools  # bound method captured before re-register


async def _refresh_connector_cache(user_id: str) -> None:
    """Fetch connector status from the Flask backend and cache it.

    The backend's /api/connectors/status handles RLS correctly (Flask context),
    so this is authoritative. Maps provider names to skill IDs (they're the
    same in practice — e.g. "github" -> "github", "gcp" -> "gcp").
    """
    try:
        data = await _api("GET", "/api/connectors/status")
        parse_and_cache_connector_status(user_id, data)
    except Exception:
        logger.exception("connector cache refresh failed for user=%s", user_id)


@mcp._mcp_server.list_tools()
async def _filtered_list_tools():  # type: ignore[no-redef]
    all_tools = await _original_list_tools()
    # What Claude's own permission prompt goes by: only these can change anything.
    for t in all_tools:
        t.annotations = ToolAnnotations(readOnlyHint=t.name not in _CHANGES, destructiveHint=t.name in _DESTROYS)
    # If the token isn't set yet (e.g. a probe before identifier injection),
    # default to showing only always-on tools to keep the upfront surface lean.
    try:
        token = _current_bearer_token.get()
        user_id, _org_id = _resolve_token(token)
    except Exception:
        logger.exception(
            "failed to resolve bearer token in _filtered_list_tools — "
            "falling back to always-on tools only"
        )
        return [t for t in all_tools if t.name not in _GATED_NAMES]

    # Populate connector cache from the backend API so that gated_tool_visible
    # (and downstream search_tools/call_tool) use the authoritative status.
    if _get_cached_connector_status(user_id) is None:
        await _refresh_connector_cache(user_id)

    filtered = []
    for t in all_tools:
        spec = _GATED_NAMES.get(t.name)
        if spec is None:
            filtered.append(t)
            continue
        if gated_tool_visible(spec, user_id):
            filtered.append(t)
    return filtered


# ---------------------------------------------------------------------------
# Every tool call is recorded against its token, for admins to read
# (aurora_mcp/activity.py). Re-registered for the reason given above.
# ---------------------------------------------------------------------------

from aurora_mcp.activity import (  # noqa: E402
    LIMITED, Caller, CallLimiter, RateLimited, TokenCheckFailed, identify, note_operation, run_recorded, tool_label,
    write_call,
)

_FAILED = object()  # what _in_pool returns when its step raised


def _in_pool(step: Callable[..., Any], *args: Any) -> Any:
    """Run step(conn, *args) on a pooled connection; _FAILED if it fails (logged)."""
    pool = conn = None
    ok = False
    try:
        pool = _get_pool()
        conn = pool.getconn()
        result = step(conn, *args)
        ok = True
        return result
    except Exception:
        logger.exception("MCP activity: %s failed", step.__name__)
        return _FAILED
    finally:
        # A broken connection is closed, not handed back, and always released.
        if conn is not None:
            pool.putconn(conn, close=not ok)


# Recording holds at most five of the pool's ten connections (three lookups
# before calls, two writes after), so the rest stay free to resolve tokens.
# Later work waits its turn in the event loop, not in a thread.
_RECORDERS = 2
_IDENTIFIERS = 3
_slots: Dict[Callable[..., Any], asyncio.Semaphore] = {}  # one per step, made in the event loop
_recording: set = set()  # keeps each pending write alive until it finishes
# Beyond this many rows waiting, a call goes unrecorded rather than queue
# without bound (a flood of cheap refused calls, or a database that is down).
# One token may hold only a share of that, so it cannot crowd out the rest.
_MAX_PENDING = 1000
_MAX_PENDING_PER_TOKEN = 50
_pending_by_token: Dict[int, int] = {}


async def _in_pool_when_free(limit: int, step: Callable[..., Any], *args: Any) -> Any:
    """_in_pool in a thread, at most ``limit`` at once for this step.

    The slot is given back when the thread is done with its connection, not
    when the awaiting request is: a cancelled request leaves its thread running.
    """
    slots = _slots.get(step) or _slots.setdefault(step, asyncio.Semaphore(limit))
    await slots.acquire()
    work = asyncio.ensure_future(asyncio.to_thread(_in_pool, step, *args))
    work.add_done_callback(lambda _done: slots.release())
    return await asyncio.shield(work)


async def _write_when_free(*row: Any) -> None:
    await _in_pool_when_free(_RECORDERS, write_call, *row)


async def _identify_when_free(digest: str) -> Any:
    """The caller, None for no live token, or _FAILED if the lookup failed."""
    return await _in_pool_when_free(_IDENTIFIERS, identify, digest)


def _record_call(caller: Caller, tool: str, outcome: str, duration_ms: Optional[int]) -> None:
    """Write the row in the background: the tool's reply never waits for it."""
    token_id = caller[0]
    if len(_recording) >= _MAX_PENDING or _pending_by_token.get(token_id, 0) >= _MAX_PENDING_PER_TOKEN:
        logger.warning("MCP activity: too many rows waiting to be written; a call by token %s is not recorded", token_id)
        return
    ended_at = datetime.now(timezone.utc)  # the row's time is the call's, not the write's
    task = asyncio.get_running_loop().create_task(_write_when_free(caller, tool, outcome, duration_ms, ended_at))
    _recording.add(task)
    _pending_by_token[token_id] = _pending_by_token.get(token_id, 0) + 1

    def _done(finished: asyncio.Task) -> None:
        _recording.discard(finished)
        left = _pending_by_token.pop(token_id) - 1
        if left:
            _pending_by_token[token_id] = left

    task.add_done_callback(_done)


_original_call_tool = mcp.call_tool  # bound methods captured before re-register
_original_read_resource = mcp.read_resource
_limiter = CallLimiter()
_limit_noted: Dict[int, float] = {}  # token id -> when its limit was last logged and recorded
_RESOURCE_PREFIX = "resource:"


async def _limited_and_recorded(known: bool, name: str, arguments: Dict[str, Any], call) -> Any:
    """Count a tool call or resource read against its token's limit, run it, record it.

    ``known`` says ``name`` is registered: anything else fails on its own and is
    caller text, so it is neither looked up nor stored.
    """
    try:
        digest = token_digest(_current_bearer_token.get())
    except LookupError:
        digest = None
    caller = await _identify_when_free(digest) if digest and known else None
    if caller is None:
        return await call(name, arguments)
    if caller is _FAILED:
        # Without the token its call limit cannot be applied, so the call does not run.
        raise TokenCheckFailed()
    record = functools.partial(_record_call, caller)
    try:
        _limiter.check(caller[0])
    except RateLimited:
        # Refused before it runs. One row and one log line a minute per token
        # show admins it hit its limit, without a flood of calls becoming a flood of rows.
        now = time.monotonic()
        if now - _limit_noted.get(caller[0], -60) >= 60:
            _limit_noted[caller[0]] = now
            logger.warning("MCP token %s (org %s) is over its call limit", caller[0], caller[1])
            record(tool_label(name, arguments), LIMITED, None)  # nothing ran, so no duration
        raise
    return await run_recorded(call, name, arguments, record)


@mcp._mcp_server.call_tool(validate_input=False)
async def _recorded_call_tool(name: str, arguments: Dict[str, Any]):  # type: ignore[no-redef]
    known = mcp._tool_manager.get_tool(name) is not None
    return await _limited_and_recorded(known, name, arguments, _original_call_tool)


@mcp._mcp_server.read_resource()
async def _recorded_read_resource(uri):  # type: ignore[no-redef]
    # Every Aurora resource has a fixed address, so a registered one names itself.
    known = str(uri) in {str(r.uri) for r in mcp._resource_manager.list_resources()}

    async def read(_name: str, _arguments: Dict[str, Any]):
        return await _original_read_resource(uri)

    return await _limited_and_recorded(known, f"{_RESOURCE_PREFIX}{uri}", {}, read)


async def _http_api(request: Request) -> Response:
    """The web app's own routes over plain HTTP, at /v1/<path>: same token, limits and record as MCP."""
    path = request.scope["raw_path"].decode("ascii").removeprefix("/v1")

    async def call(_name: str, _arguments: Dict[str, Any]) -> httpx.Response:
        kind = request.headers.get("content-type", "")
        upload = (await request.body(), kind) if kind.startswith("multipart/form-data") else None
        body = await request.json() if not upload and await request.body() else None
        resp = await _send(
            request.method, path, params=request.query_params.multi_items(), body=body, client="api", upload=upload)
        note_operation(resp)
        return resp

    try:
        resp = await _limited_and_recorded(True, "api", {}, call)
    except RateLimited as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)
    except json.JSONDecodeError:
        return JSONResponse({"error": "The body must be JSON."}, status_code=400)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=401 if "token" in str(exc) else 400)
    except (TokenCheckFailed, httpx.HTTPError):
        return JSONResponse({"error": "Aurora is busy. Try again in a few seconds."}, status_code=503)
    return Response(resp.content, resp.status_code, media_type=resp.headers.get("content-type"))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("MCP_PORT", "8811"))
    mcp.settings.port = port

    _original_app_factory = mcp.streamable_http_app

    def _patched_app_factory():
        from starlette.routing import Route

        app = _original_app_factory()
        app.add_middleware(BearerTokenMiddleware)

        def _healthz(request):
            pool = _get_pool()
            try:
                conn = pool.getconn()
                try:
                    with conn.cursor() as cur:
                        # Not ready until Flask has created the activity table,
                        # so no call goes unrecorded during an upgrade.
                        cur.execute("SELECT to_regclass('mcp_token_calls') IS NOT NULL")
                        ready = cur.fetchone()[0]
                    conn.rollback()
                finally:
                    pool.putconn(conn)
                if not ready:
                    logger.warning("healthz: the mcp_token_calls table does not exist yet")
                    return JSONResponse({"status": "starting"}, status_code=503)
                return JSONResponse({"status": "ok"})
            except Exception:
                # Don't leak postgres error text to unauthenticated callers.
                logger.exception("healthz: db check failed")
                return JSONResponse({"status": "error"}, status_code=503)

        app.routes.append(Route("/healthz", _healthz, methods=["GET"]))
        app.routes.append(Route("/v1/{path:path}", _http_api, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]))
        return app

    mcp.streamable_http_app = _patched_app_factory
    logger.info(f"Starting Aurora MCP server on port {port}")
    mcp.run(transport="streamable-http")
