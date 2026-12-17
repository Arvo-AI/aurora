"""Routes for registering customer-supplied MCP servers as a connector.

A server is only ever stored after a successful handshake, so a bad URL or
token surfaces at registration instead of mid-incident.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

from flask import Blueprint, jsonify, request
from pydantic import ValidationError

from connectors.mcp_connector.client import (
    AUTH_TYPES,
    MAX_TOOLS_PER_SERVER,
    TRANSPORTS,
    MCPAuthError,
    MCPConnectionError,
    probe,
)
from connectors.mcp_connector.entra import (
    EntraApp,
    EntraError,
    LinkStatus,
    Resolution,
    is_entra,
    user_tokens,
)
from connectors.mcp_connector.oauth import (
    AuthServer,
    OAuthDiscoveryError,
    OAuthRegistrationUnsupported,
    build_authorize_url,
    discover,
    exchange_code,
    register_client,
)
from connectors.mcp_connector.store import (
    max_servers,
    list_servers,
    find_server,
    find_server_strict,
    is_read_tool,
    remove_server,
    server_summary,
    set_tool_mode,
    slugify_label,
    upsert_server,
    TOOL_MODES,
)
from utils.auth.connector_access import access_for
from utils.auth.enforcer import enforce_with_reload
from utils.auth.oauth2_state_cache import retrieve_oauth2_state, store_oauth2_state
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request
from utils.auth.token_management import list_mcp_user_credentials
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

mcp_bp = Blueprint("mcp_servers", __name__)

MAX_URL_CHARS = 2048
MAX_TOKEN_CHARS = 4096
MAX_HEADER_NAME_CHARS = 64

# Namespaces this connector's OAuth state so a state minted for Notion or Jira
# cannot be redeemed here.
_OAUTH_ENDPOINT = "mcp_server"
# Registering a per-user server and linking one's own account are separate
# flows with separate permissions, so neither state can complete the other.
_ENTRA_REGISTER_ENDPOINT = "mcp_entra_register"
_ENTRA_LINK_ENDPOINT = "mcp_entra_link"

MAX_CLIENT_ERROR_CHARS = 300


def _client_error(exc: BaseException) -> str:
    """One short, single-line reason safe to return to the caller.

    Registration failures have to be actionable -- "set MCP_ALLOW_PRIVATE_TARGETS"
    or "check the token" -- so the messages our own exception types carry are
    deliberately surfaced rather than replaced with a generic string.

    What is *not* safe is the text a third party put in the exception.
    ``MCPConnectionError`` wraps whatever the MCP SDK or the network stack
    raised, which can run to many lines and carry internal detail. Collapsing
    whitespace and truncating strips the multi-line shape a traceback or a
    gateway error page would have, leaving the one-line cause.
    """
    return " ".join(str(exc).split())[:MAX_CLIENT_ERROR_CHARS]


def _redirect_uri() -> str:
    """The fixed callback URL registered with every provider.

    Always derived from server config, never reflected from the request: a
    attacker-supplied redirect_uri is the classic way to steal an auth code.
    """
    frontend = (os.getenv("FRONTEND_URL") or "").rstrip("/")
    return f"{frontend}/mcp/callback"


def _parse_auth(data: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Build the auth config from a request body. Returns (auth, error)."""
    auth_type = str(data.get("authType") or data.get("auth_type") or "none").lower()
    if auth_type == "entra":
        return {}, "Use the Entra sign-in flow to connect this server"
    if auth_type not in AUTH_TYPES:
        return {}, f"authType must be one of: {', '.join(AUTH_TYPES)}"
    if auth_type == "oauth":
        # There is no token to accept here -- OAuth servers go through
        # /oauth/start so the user can consent in a browser.
        return {}, "Use the OAuth flow to connect this server"
    if auth_type == "none":
        return {"type": "none"}, ""

    token = data.get("token") or ""
    if not isinstance(token, str) or not token.strip():
        return {}, "token is required for this authType"
    if len(token) > MAX_TOKEN_CHARS:
        return {}, "token is too long"
    auth: Dict[str, Any] = {"type": auth_type, "token": token.strip()}
    # Length only, never the value. A credential that arrives truncated is
    # indistinguishable from a wrong one in the server's 401, and this is the
    # only way to tell "the user pasted a bad token" from "the form mangled it".
    logger.info(
        "[MCP] Parsed %s auth, token length %d", auth_type, len(token.strip())
    )

    if auth_type == "header":
        name = data.get("headerName") or data.get("header_name") or ""
        if not isinstance(name, str) or not name.strip():
            return {}, "headerName is required when authType is 'header'"
        if len(name) > MAX_HEADER_NAME_CHARS or not name.replace("-", "").isalnum():
            return {}, "headerName must be alphanumeric with dashes"
        auth["header_name"] = name.strip()
    return auth, ""


_LABEL_REQUIRED = "label is required (letters, digits and dashes)"


def _probe_sync(url: str, auth: Dict[str, Any], transport: str, on_refresh=None):
    """Run the async probe from Flask's synchronous request context."""
    return asyncio.run(probe(url, auth, transport, on_refresh))


def _register(
    user_id: str,
    data: Dict[str, Any],
    label: str,
    *,
    probe_token: str | None = None,
    create_only: bool = False,
) -> Tuple[Any, int]:
    """Validate, probe, and store one server. Returns (flask_response, status).

    ``probe_token``: a per-user server is probed with this bearer token instead of
    the caller's stored link (a registration that has not stored one yet).
    ``create_only``: refuse with 409 when the label exists by the time of the write.
    """
    url = str(data.get("url") or "").strip()
    if not url or len(url) > MAX_URL_CHARS:
        return jsonify({"error": "url is required"}), 400

    # Absent or unrecognised means "detect it": the probe tries streamable HTTP
    # then SSE and returns whichever worked. Only an explicit stored value is
    # honoured, so a refresh skips re-detection.
    transport = str(data.get("transport") or "auto").lower()
    if transport not in TRANSPORTS:
        transport = "auto"

    # ``_auth`` is set only by oauth_complete and refresh, which pass a dict they
    # built. create_server strips it so a client cannot inject a token blob.
    auth = data.get("_auth")
    if not auth:
        auth, auth_error = _parse_auth(data)
        if auth_error:
            return jsonify({"error": auth_error}), 400

    tool_modes = _tool_modes(data)

    # The probe can refresh an OAuth token; keep whichever blob we end up with
    # so the stored credentials are the ones that actually worked.
    final_auth: Dict[str, Any] = dict(auth)

    def _capture(new_auth: Dict[str, Any]) -> None:
        final_auth.clear()
        final_auth.update(new_auth)

    probe_auth, refusal = _probe_auth(user_id, label, url, auth, probe_token)
    if refusal:
        return refusal
    try:
        tools, transport_used = _probe_sync(url, probe_auth, transport, _capture)
    except Exception as exc:
        return _probe_failure(user_id, exc)

    truncated = len(tools) > MAX_TOOLS_PER_SERVER
    if truncated:
        # Keep reads first so a cap can never strand the tools the agent is
        # most likely to need (GitHub's MCP exposes 49).
        tools = sorted(tools, key=lambda t: not is_read_tool(t))[:MAX_TOOLS_PER_SERVER]

    server = {
        "label": label,
        "url": url,
        "transport": transport_used,
        "auth": final_auth,
        "tool_modes": tool_modes,
        "tools": tools,
        "validated_at": datetime.now(timezone.utc).isoformat(),
    }

    ok, error, status = upsert_server(user_id, server, create_only=create_only)
    if not ok:
        return jsonify({"error": error}), status

    logger.info(
        "[MCP] Registered server '%s' for user %s (%d tools, transport=%s)",
        sanitize(label), sanitize(user_id), len(tools), transport_used,
    )
    return jsonify({
        "success": True,
        "server": server_summary(server),
        **({"warning": f"Only the first {MAX_TOOLS_PER_SERVER} tools were registered."}
           if truncated else {}),
    }), 200


def _tool_modes(data: Dict[str, Any]) -> Dict[str, str]:
    """Per-tool overrides carried through rather than rebuilt: a refresh re-probes
    the server, and dropping these would silently reset every one the user set."""
    raw_modes = data.get("toolModes") or data.get("tool_modes") or {}
    if not isinstance(raw_modes, dict):
        return {}
    return {k: v for k, v in raw_modes.items() if isinstance(k, str) and v in TOOL_MODES}


def _probe_auth(
    user_id: str, label: str, url: str, auth: Dict[str, Any], probe_token: str | None,
) -> Tuple[Dict[str, Any], Tuple[Any, int] | None]:
    """The auth to probe with, or a refusal. A per-user server is probed as the
    caller: with ``probe_token`` when given, else with their stored link."""
    if not is_entra(auth):
        return auth, None
    if probe_token:
        return {"type": "bearer", "token": probe_token}, None
    match user_tokens.resolve(
        user_id, {"label": label, "url": url, "auth": auth}, get_org_id_from_request()
    ):
        case Resolution(LinkStatus.LINKED, str() as token):
            return {"type": "bearer", "token": token}, None
        case Resolution(LinkStatus.UNAVAILABLE):
            return auth, (jsonify({"error": "Microsoft Entra could not be reached. Try again shortly."}), 503)
        case _:
            return auth, (jsonify({"error": "Connect your account to this server first"}), 400)


def _probe_failure(user_id: str, exc: Exception) -> Tuple[Any, int]:
    """The response for a probe that raised."""
    if isinstance(exc, ValueError):  # SSRF / malformed URL — message is user-facing
        logger.warning("[MCP] Rejected target for user %s: %s", sanitize(user_id), sanitize(exc))
        return jsonify({"error": _client_error(exc)}), 400
    if isinstance(exc, MCPAuthError):
        return jsonify({"error": _client_error(exc)}), 400
    if isinstance(exc, MCPConnectionError):
        logger.warning("[MCP] Probe failed for user %s: %s", sanitize(user_id), sanitize(exc))
        return jsonify({"error": f"Could not reach the MCP server: {_client_error(exc)}"}), 502
    # Called from the probe's except block, so the traceback is still current.
    logger.exception("[MCP] Unexpected probe failure for user %s", sanitize(user_id))
    return jsonify({"error": "Failed to connect to the MCP server"}), 502


@mcp_bp.route("/servers/detect", methods=["POST"])
@require_permission("connectors", "write")
def detect(user_id):
    """Report what a URL needs to connect, so the user does not have to know.

    Nothing is persisted. Returns one of:
      ``none``   -- handshake succeeded unauthenticated
      ``oauth``  -- rejected us, and advertises an authorization server
      ``token``  -- rejected us, with no OAuth metadata: needs an API key

    Transport is detected by the same probe, so neither field has to be asked.
    A server that answers 403 rather than 401 is indistinguishable from one that
    is merely forbidden, which is why the form keeps a manual override.
    """
    url = str((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not url or len(url) > MAX_URL_CHARS:
        return jsonify({"error": "url is required"}), 400

    try:
        _, transport_used = _probe_sync(url, {"type": "none"}, "auto")
        return jsonify({"authType": "none", "transport": transport_used})
    except ValueError as exc:  # SSRF / malformed URL -- message is user-facing
        return jsonify({"error": _client_error(exc)}), 400
    except MCPAuthError:
        pass  # Needs credentials; which kind is decided below.
    except MCPConnectionError as exc:
        logger.warning("[MCP] Detect failed for user %s: %s", sanitize(user_id), sanitize(exc))
        return jsonify({"error": f"Could not reach the MCP server: {_client_error(exc)}"}), 502
    except Exception:
        logger.exception("[MCP] Unexpected detect failure for user %s", sanitize(user_id))
        return jsonify({"error": "Failed to connect to the MCP server"}), 502

    try:
        asyncio.run(discover(url))
    except Exception:
        # No OAuth metadata is a normal outcome, not an error: it means the
        # server wants a plain API token.
        return jsonify({"authType": "token"})
    return jsonify({"authType": "oauth"})


@mcp_bp.route("/servers/oauth/start", methods=["POST"])
@require_permission("connectors", "write")
def oauth_start(user_id):
    """Discover the server's OAuth provider, register Aurora, return a consent URL.

    Nothing is persisted as a connected server here -- only the short-lived
    flow state. The server is stored in ``oauth_complete`` after a handshake.
    """
    data = request.get_json(silent=True) or {}
    label = slugify_label(data.get("label"))
    if not label:
        return jsonify({"error": _LABEL_REQUIRED}), 400
    if find_server(user_id, label):
        return jsonify({"error": f"A server labelled '{label}' already exists"}), 409

    url = str(data.get("url") or "").strip()
    if not url or len(url) > MAX_URL_CHARS:
        return jsonify({"error": "url is required"}), 400

    # Absent or unrecognised means "detect it": the probe tries streamable HTTP
    # then SSE and returns whichever worked. Only an explicit stored value is
    # honoured, so a refresh skips re-detection.
    transport = str(data.get("transport") or "auto").lower()
    if transport not in TRANSPORTS:
        transport = "auto"

    try:
        auth_server = asyncio.run(discover(url))
        creds = asyncio.run(register_client(auth_server, _redirect_uri()))
        client_id, client_secret = creds["client_id"], creds.get("client_secret")
    except ValueError as exc:  # SSRF guard on a discovered endpoint
        logger.warning("[MCP] OAuth target rejected for %s: %s", sanitize(user_id), sanitize(exc))
        return jsonify({"error": _client_error(exc)}), 400
    except OAuthRegistrationUnsupported as exc:
        return jsonify({"error": _client_error(exc)}), 400
    except OAuthDiscoveryError as exc:
        return jsonify({"error": _client_error(exc)}), 400
    except Exception:
        logger.exception("[MCP] OAuth discovery failed for user %s", sanitize(user_id))
        return jsonify({"error": "Could not start the OAuth flow for this server"}), 502

    state = secrets.token_urlsafe(32)
    authorize_url, verifier = build_authorize_url(
        auth_server, client_id, _redirect_uri(), state, url
    )
    # The verifier never leaves Aurora; the cache ties it to this user + flow.
    store_oauth2_state(
        state,
        user_id,
        _OAUTH_ENDPOINT,
        project_id=json.dumps({
            "label": label, "url": url, "transport": transport,
            "client_id": client_id, "client_secret": client_secret,
            "token_endpoint": auth_server.token_endpoint,
        }),
        code_verifier=verifier,
    )
    logger.info("[MCP] OAuth flow started for '%s' (user %s)", sanitize(label), sanitize(user_id))
    return jsonify({"authorizeUrl": authorize_url, "state": state})


@mcp_bp.route("/servers/oauth/complete", methods=["POST"])
@require_permission("connectors", "write")
def oauth_complete(user_id):
    """Redeem the authorization code, handshake, and store the server."""
    data = request.get_json(silent=True) or {}
    code, state = data.get("code"), data.get("state")
    if not code or not state:
        return jsonify({"error": "code and state are required"}), 400

    flow = retrieve_oauth2_state(state)
    if not flow:
        return jsonify({"error": "Invalid or expired OAuth state"}), 400
    # Both checks matter: user_id stops one user redeeming another's code, and
    # endpoint stops a state minted for a different connector being replayed here.
    if flow.get("user_id") != user_id or flow.get("endpoint") != _OAUTH_ENDPOINT:
        logger.warning("[MCP] OAuth state mismatch for user %s", sanitize(user_id))
        return jsonify({"error": "OAuth state mismatch"}), 400

    verifier = flow.get("code_verifier")
    try:
        meta = json.loads(flow.get("project_id") or "{}")
    except ValueError:
        meta = {}
    label, url = meta.get("label"), meta.get("url")
    if not (verifier and label and url):
        return jsonify({"error": "OAuth state is incomplete; start again"}), 400

    try:
        auth = asyncio.run(exchange_code(
            AuthServer(
                issuer=url,
                authorization_endpoint="",  # unused on the token leg
                token_endpoint=meta["token_endpoint"],
                registration_endpoint=None,
                scopes_supported=(),
            ),
            meta["client_id"], meta.get("client_secret"),
            code, verifier, _redirect_uri(), url,
        ))
    except ValueError as exc:
        return jsonify({"error": _client_error(exc)}), 400
    except OAuthDiscoveryError as exc:
        return jsonify({"error": f"Could not complete authorization: {_client_error(exc)}"}), 400
    except Exception:
        logger.exception("[MCP] Token exchange failed for user %s", sanitize(user_id))
        return jsonify({"error": "Could not complete the OAuth flow"}), 502

    return _register(user_id, {
        "url": url,
        "transport": meta.get("transport", "streamable_http"),
        "_auth": auth,
    }, label)


@mcp_bp.route("/servers", methods=["GET"])
@require_permission("connectors", "read")
def get_servers(user_id):
    """List registered MCP servers, without credentials.

    The org's connector access rules decide which servers a member may use.
    Those who manage connectors still see every server, to refresh or remove
    it; a per-user server carries the caller's link status only where they may use it.
    """
    org_id = get_org_id_from_request()
    access = access_for(user_id)
    manages = enforce_with_reload(user_id, org_id, "connectors", "write")
    summaries = []
    for s in list_servers(user_id):
        usable = access.may_use(f"mcp:{s['label']}")
        if not usable and not manages:
            continue
        summary = server_summary(s)
        if usable and is_entra(s.get("auth")):
            summary["link"] = user_tokens.link_status(user_id, s, org_id)
            summary["linked"] = summary["link"] == LinkStatus.LINKED
        summaries.append(summary)
    return jsonify({
        "servers": summaries,
        "maxServers": max_servers(),
    })


@mcp_bp.route("/servers", methods=["POST"])
@require_permission("connectors", "write")
def create_server(user_id):
    """Register a new MCP server after a successful handshake."""
    data = request.get_json(silent=True) or {}
    label = slugify_label(data.get("label"))
    if not label:
        return jsonify({"error": _LABEL_REQUIRED}), 400
    if find_server(user_id, label):
        return jsonify({"error": f"A server labelled '{label}' already exists"}), 409
    data.pop("_auth", None)
    return _register(user_id, data, label)


@mcp_bp.route("/servers/<label>/refresh", methods=["POST"])
@require_permission("connectors", "write")
def refresh_server(user_id, label):
    """Re-probe a stored server and update its cached tool list."""
    existing = find_server(user_id, label)
    if not existing:
        return jsonify({"error": "Unknown MCP server"}), 404

    auth = existing.get("auth") or {}
    return _register(user_id, {
        "url": existing.get("url"),
        "transport": existing.get("transport"),
        "toolModes": existing.get("tool_modes") or {},
        # Reuse the stored credentials verbatim rather than re-deriving them:
        # an OAuth blob cannot be rebuilt from form fields.
        "_auth": auth,
    }, existing["label"])


def _json_object() -> Dict[str, Any] | None:
    """The request body when it is a JSON object, else None (a list or scalar is a 400)."""
    data = request.get_json(silent=True)
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


@mcp_bp.route("/servers/entra/start", methods=["POST"])
@require_permission("connectors", "write")
def entra_start(user_id):
    """Start registering a per-user Entra server. The registrar signs in first;
    ``entra_register_complete`` stores the server once it lists tools for them."""
    data = _json_object()
    if data is None:
        return jsonify({"error": "Expected a JSON object"}), 400
    label = slugify_label(data.get("label"))
    if not label:
        return jsonify({"error": _LABEL_REQUIRED}), 400
    if find_server(user_id, label):
        return jsonify({"error": f"A server labelled '{label}' already exists"}), 409
    url = str(data.get("url") or "").strip()
    if not url or len(url) > MAX_URL_CHARS:
        return jsonify({"error": "url is required"}), 400
    try:
        app = EntraApp.model_validate(data)
    except ValidationError as exc:
        fields = ", ".join(str(e["loc"][0]) for e in exc.errors())
        return jsonify({"error": f"Check the Entra settings: {fields}"}), 400
    transport = str(data.get("transport") or "auto").lower()
    return jsonify(_entra_sign_in(
        user_id, _ENTRA_REGISTER_ENDPOINT, app, label, url,
        transport if transport in TRANSPORTS else "auto",
    ))


@mcp_bp.route("/servers/<label>/entra/link", methods=["POST"])
@require_permission("connectors", "read")
def entra_link(user_id, label):
    """Start linking the caller's own Microsoft account to a per-user server."""
    server = find_server(user_id, label)
    if not server or not is_entra(server.get("auth")) or not _may_use(user_id, server["label"]):
        return jsonify({"error": _UNKNOWN_PER_USER_SERVER}), 404
    return jsonify(_entra_sign_in(
        user_id, _ENTRA_LINK_ENDPOINT, EntraApp.model_validate(server["auth"]),
        server["label"], server["url"],
    ))


_UNKNOWN_PER_USER_SERVER = "Unknown per-user MCP server"


def _may_use(user_id: str, label: str) -> bool:
    """Whether the org's connector access rules let this member use the server."""
    return access_for(user_id).may_use(f"mcp:{label}")


def _entra_sign_in(
    user_id: str, endpoint: str, app: EntraApp, label: str, url: str, transport: str = "auto"
) -> Dict[str, str]:
    state = secrets.token_urlsafe(32)
    authorize_url, verifier = app.authorize_url(_redirect_uri(), state)
    # The client secret stays in the state cache with the verifier, never in the
    # browser. The org is the one this request was authorized in, so the flow
    # cannot be completed in another.
    flow = {
        "label": label, "url": url, "auth": app.model_dump(), "transport": transport,
        "org_id": get_org_id_from_request(),
    }
    store_oauth2_state(state, user_id, endpoint, project_id=json.dumps(flow), code_verifier=verifier)
    return {"authorizeUrl": authorize_url, "state": state}


class _SignInRefused(Exception):
    """A sign-in that cannot be completed. The message is safe to show."""


def _redeem_entra(user_id: str, endpoint: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Check the sign-in state and redeem its code. Returns ``(sign_in, grant)``.

    Raises _SignInRefused, answered with a 400.
    """
    data = _json_object()
    if data is None:
        raise _SignInRefused("Expected a JSON object")
    code, state = data.get("code"), data.get("state")
    if not isinstance(code, str) or not isinstance(state, str) or not code or not state:
        raise _SignInRefused("code and state are required")
    flow = retrieve_oauth2_state(state)
    if not flow:
        raise _SignInRefused("Invalid or expired sign-in state")
    if flow.get("user_id") != user_id or flow.get("endpoint") != endpoint:
        logger.warning("[MCP] Entra state mismatch for user %s", sanitize(user_id))
        raise _SignInRefused("Sign-in state mismatch")
    # Written by _entra_sign_in and bound to this user above, so it is trusted.
    sign_in = json.loads(flow["project_id"])
    # Completing in another org than the one that authorized the start would
    # store the server or link where that check never happened.
    if not sign_in.get("org_id") or sign_in["org_id"] != get_org_id_from_request():
        logger.warning("[MCP] Entra sign-in completed in another org by user %s", sanitize(user_id))
        raise _SignInRefused("Sign-in started in another organization; start again")
    app = EntraApp.model_validate(sign_in["auth"])
    try:
        grant = app.grant({
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": _redirect_uri(), "code_verifier": flow["code_verifier"],
        })
    except EntraError as exc:
        raise _SignInRefused(_client_error(exc)) from exc
    if not grant.get("refresh_token"):
        raise _SignInRefused("Entra did not issue a refresh token")
    return sign_in, grant


@mcp_bp.route("/servers/entra/register/complete", methods=["POST"])
@require_permission("connectors", "write")
def entra_register_complete(user_id):
    """Redeem the registrar's code, store the server once it lists tools for
    them, then keep their link. Needs ``connectors:write`` now, not only at the start."""
    try:
        sign_in, grant = _redeem_entra(user_id, _ENTRA_REGISTER_ENDPOINT)
    except _SignInRefused as exc:
        return jsonify({"error": str(exc)}), 400
    label, org_id = sign_in["label"], sign_in["org_id"]
    # Probed with the fresh access token, which is neither stored nor cached: a
    # server that refuses it must leave no link behind.
    response, status = _register(
        user_id,
        {"url": sign_in["url"], "transport": sign_in["transport"], "_auth": sign_in["auth"]},
        label,
        probe_token=grant["access_token"],
        create_only=True,
    )
    if status != 200:
        return response, status
    try:
        user_tokens.link(user_id, org_id, {"label": label, "url": sign_in["url"], "auth": sign_in["auth"]}, grant)
    except Exception:
        logger.exception("[MCP] Could not keep the link for '%s', removing the server", sanitize(label))
        return _roll_back_registration(user_id, org_id, label)
    return response, status


def _roll_back_registration(user_id: str, org_id: str, label: str) -> Tuple[Any, int]:
    """Remove a server whose registrar's link could not be kept, with every link to it.

    Another member may have linked in the moment the server was visible. Says
    so when the server could not be removed, rather than claim it was not added.
    """
    try:
        removed = remove_server(user_id, label)
    except Exception:
        logger.exception("[MCP] Could not remove '%s' after a failed link", sanitize(label))
        removed = False
    if removed:
        try:
            user_tokens.revoke(user_id, org_id, label=label)
        except Exception:
            logger.exception("[MCP] Could not drop links to '%s'", sanitize(label))
        return jsonify({"error": "Could not save your account link; the server was not added"}), 500
    return jsonify({
        "error": "Could not save your account link. The server was added: connect your "
                 "account from the server list, or remove the server.",
    }), 500


def _changed_since_sign_in(user_id: str, sign_in: Dict[str, Any]) -> Tuple[Any, int] | None:
    """A refusal unless the caller may still use the server, and it has exactly
    the settings the sign-in started with.

    Read strictly: a list that cannot be read is not a server that was removed.
    """
    label = sign_in["label"]
    try:
        server = find_server_strict(user_id, label)
    except Exception as exc:
        logger.warning("[MCP] Could not read servers to link '%s': %s", sanitize(label), type(exc).__name__)
        return jsonify({"error": "Could not read the server list; try again shortly"}), 503
    if server and not _may_use(user_id, label):
        return jsonify({"error": _UNKNOWN_PER_USER_SERVER}), 404
    if server and is_entra(server.get("auth")) and server.get("url") == sign_in["url"]:
        try:
            if EntraApp.model_validate(server["auth"]).model_dump() == sign_in["auth"]:
                return None
        except ValidationError:
            pass
    return jsonify({"error": "This server changed while you signed in; try again"}), 409


@mcp_bp.route("/servers/entra/complete", methods=["POST"])
@require_permission("connectors", "read")
def entra_complete(user_id):
    """Redeem the caller's code and keep it as their own link to an existing server."""
    try:
        sign_in, grant = _redeem_entra(user_id, _ENTRA_LINK_ENDPOINT)
    except _SignInRefused as exc:
        return jsonify({"error": str(exc)}), 400
    # The server may have been removed or reconfigured while the user signed in.
    refusal = _changed_since_sign_in(user_id, sign_in)
    if refusal:
        return refusal
    label, org_id = sign_in["label"], sign_in["org_id"]
    key = user_tokens.link(
        user_id, org_id, {"label": label, "url": sign_in["url"], "auth": sign_in["auth"]}, grant
    )
    # Again after the write: a removal that landed in between has already
    # dropped the server's links, and would not see this one.
    refusal = _changed_since_sign_in(user_id, sign_in)
    if refusal:
        # Only this sign-in's link: a newer one for the same server stays.
        user_tokens.revoke(user_id, org_id, user_id=user_id, label=label, link_id=key.link_id)
        return refusal
    logger.info("[MCP] User %s linked '%s'", sanitize(user_id), sanitize(label))
    return jsonify({"success": True, "linked": True})


@mcp_bp.route("/servers/<label>/entra/link", methods=["DELETE"])
@require_permission("connectors", "read")
def entra_unlink(user_id, label):
    """Forget the caller's own credential for a per-user server."""
    if not user_tokens.revoke(user_id, get_org_id_from_request(), user_id=user_id, label=slugify_label(label)):
        return jsonify({"error": "Not linked"}), 404
    return jsonify({"success": True, "linked": False})


@mcp_bp.route("/servers/<label>/tools/<tool_name>", methods=["PATCH"])
@require_permission("connectors", "write")
def patch_tool_mode(user_id, label, tool_name):
    """Set one tool's mode to allow or confirm.

    Scoped to a single tool so the caller never has to round-trip the whole
    server definition (and its cached tool list) to change one setting.
    """
    mode = str((request.get_json(silent=True) or {}).get("mode", ""))
    ok, error = set_tool_mode(user_id, label, tool_name, mode)
    if not ok:
        return jsonify({"error": error}), 404 if "Unknown" in error else 400
    logger.info(
        "[MCP] Tool '%s' on '%s' set to '%s' for user %s",
        sanitize(tool_name), sanitize(label), sanitize(mode), sanitize(user_id),
    )
    return jsonify({"success": True, "mode": mode})


@mcp_bp.route("/servers/<label>", methods=["DELETE"])
@require_permission("connectors", "write")
def delete_server(user_id, label):
    """Remove one server; removing the last one deletes the stored secret."""
    if not remove_server(user_id, label):
        return jsonify({"error": "Unknown MCP server"}), 404
    user_tokens.revoke(user_id, get_org_id_from_request(), label=slugify_label(label))
    logger.info("[MCP] Removed server '%s' for user %s", sanitize(label), sanitize(user_id))
    return jsonify({"success": True, "remaining": len(list_servers(user_id))})


@mcp_bp.route("/links", methods=["GET"])
@require_permission("connectors", "write")
def list_links(user_id):
    """Every member's account links, without credentials."""
    return jsonify({"links": list_mcp_user_credentials(user_id, get_org_id_from_request())})


@mcp_bp.route("/links/<int:link_id>", methods=["DELETE"])
@require_permission("connectors", "write")
def revoke_link(user_id, link_id):
    """Delete one member's account link, by the id the member-links list returns."""
    if not user_tokens.revoke(user_id, get_org_id_from_request(), row_id=link_id):
        return jsonify({"error": "Not linked"}), 404
    return jsonify({"success": True})


@mcp_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    """Connection status: connected when at least one server is registered."""
    servers = list_servers(user_id)
    return jsonify({
        "connected": bool(servers),
        "serverCount": len(servers),
        "toolCount": sum(len(s.get("tools") or []) for s in servers),
        "servers": [server_summary(s) for s in servers],
    })
