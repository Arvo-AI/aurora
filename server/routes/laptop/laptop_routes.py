"""Laptops, as a signed-in person sees them: list, connect, share, disconnect, claim."""

import hashlib
import logging

from flask import Blueprint, jsonify, request

from services.laptop import accounts, anonymous_accounts_enabled, channel, runner_enabled, store
from services.laptop.routing import runnable_tools, scope_names
from utils.auth.rbac_decorators import require_auth_only, require_permission
from utils.auth.stateless_auth import get_org_id_from_request
from utils.web.limiter_ext import limiter

logger = logging.getLogger(__name__)

laptop_bp = Blueprint("laptop", __name__, url_prefix="/api/laptops")


def _row(install, live: set, viewer_id: str, names: dict) -> dict:
    inventory = install.inventory if isinstance(install.inventory, dict) else {}
    runnable = runnable_tools(inventory)
    return {
        "id": install.id,
        "name": install.name or "laptop",
        # Whose logins it acts with. It runs commands for that person only,
        # unless they share it with the organization.
        "owner": names.get(install.user_id, ""),
        "mine": install.user_id == viewer_id,
        "shared": install.shared,
        "online": install.id in live,
        "lastSeenAt": install.last_seen_at.isoformat() if install.last_seen_at else None,
        "connectedAt": install.created_at.isoformat() if install.created_at else None,
        "cliVersion": install.cli_version,
        "platform": install.platform,
        "programs": [
            # For `api`, the names are the tools read through their own API.
            {"program": program, "inScope": scope_names(program, tool)}
            for program, tool in sorted(runnable.items())
        ],
        "foundNotRun": sorted({
            str(tool.get("label") or tool.get("id"))
            for tool in inventory.get("tools") or []
            if isinstance(tool, dict) and not tool.get("runnable") and tool.get("id")
        }),
    }


@laptop_bp.route("", methods=["GET"])
@require_permission("connectors", "read")
def list_laptops(user_id):
    org_id = get_org_id_from_request()
    installs = store.org_installs(user_id, org_id) if runner_enabled() else []
    live = channel.live_ids(install.id for install in installs)
    names = store.owner_names(install.user_id for install in installs)
    return jsonify({
        "enabled": runner_enabled(),
        "laptops": [_row(i, live, user_id, names) for i in installs],
    })


@laptop_bp.route("", methods=["POST"])
@require_permission("connectors", "write")
@limiter.limit("5 per minute;20 per hour")
def connect_laptop(user_id):
    """Mint a token for a laptop that joins this org: `aurora setup --token <token>`."""
    if not runner_enabled():
        return jsonify({"error": "The laptop runner is turned off on this install."}), 404
    org_id = get_org_id_from_request()
    body = _body()
    name = body.get("name") if isinstance(body.get("name"), str) else ""
    try:
        with store.org_cursor(user_id, org_id) as cur:
            install_id, token = store.create_install(cur, org_id, user_id, name=name.strip())
    except Exception:
        logger.exception("[Laptop] could not create an install")
        return jsonify({"error": "Could not connect a laptop."}), 500
    if install_id is None:
        return jsonify({"error": token}), 409
    return jsonify({
        "id": install_id,
        "token": token,
        "command": "aurora setup --token %s" % token,
    }), 201


@laptop_bp.route("/<install_id>", methods=["PATCH"])
@require_permission("connectors", "write")
def share_laptop(user_id, install_id):
    """Share a laptop with the organization, or stop. Only its owner can: it acts with their logins."""
    body = _body()
    shared = body.get("shared")
    if not isinstance(shared, bool):
        return jsonify({"error": "Send 'shared' as true or false."}), 400
    org_id = get_org_id_from_request()
    try:
        with store.org_cursor(user_id, org_id) as cur:
            owner = store.owner_of(cur, org_id, install_id)
            changed = owner == user_id and store.set_shared(cur, org_id, install_id, user_id, shared)
    except Exception:
        logger.exception("[Laptop] could not change whether a laptop is shared")
        return jsonify({"error": "Could not change who can use the laptop."}), 500
    if owner is None:
        return jsonify({"error": "Laptop not found."}), 404
    if owner != user_id:
        return jsonify({"error": "Only the laptop's owner can share it."}), 403
    if not changed:
        return jsonify({"error": "Laptop not found."}), 404
    return jsonify({"ok": True, "shared": shared})


@laptop_bp.route("/<install_id>", methods=["DELETE"])
@require_permission("connectors", "write")
def disconnect_laptop(user_id, install_id):
    org_id = get_org_id_from_request()
    try:
        with store.org_cursor(user_id, org_id) as cur:
            removed = store.revoke_install(cur, org_id, install_id)
    except Exception:
        logger.exception("[Laptop] could not revoke an install")
        return jsonify({"error": "Could not disconnect the laptop."}), 500
    if not removed:
        return jsonify({"error": "Laptop not found."}), 404
    return jsonify({"ok": True})


def _body() -> dict:
    """The JSON body when it is an object. Anything else (a list, a string, not JSON) is empty."""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _link_key() -> str:
    """Rate-limit bucket for the sign-in by link: one per link.

    The request comes through the frontend's proxy with no user on it, so the
    usual key would put every visitor of the install in one bucket.
    """
    body = request.get_json(silent=True)
    code = body.get("code") if isinstance(body, dict) and isinstance(body.get("code"), str) else ""
    return "laptop-link:%s" % hashlib.sha256(code.encode("utf-8")).hexdigest()[:24]


@laptop_bp.route("/enter", methods=["POST"])
@limiter.limit("10 per minute;30 per hour", key_func=_link_key)
def laptop_enter():
    """Sign someone with no Aurora session in to the workspace their claim link is for.

    Public, like the link: whoever holds the link from the laptop may claim
    the workspace, and this is the same power with no form in front of it. No
    permission decorator, because there is no user yet; the link is the proof
    and it is used up here. The answer is not a session: it is a one-time
    token the frontend redeems at /api/auth/handoff within two minutes.
    """
    if not anonymous_accounts_enabled():
        return jsonify({"error": "This Aurora does not create accounts from the CLI.",
                        "code": "SIGNUP_REQUIRED"}), 403
    body = _body()
    code = body.get("code") if isinstance(body.get("code"), str) else ""
    try:
        token = accounts.enter(code)
    except accounts.ClaimError as exc:
        return jsonify({"error": exc.message}), exc.status
    except Exception:
        logger.exception("[Laptop] could not sign in with a claim link")
        return jsonify({"error": "Could not sign in with this link."}), 500
    return jsonify({"handoff": token})


@laptop_bp.route("/workspace", methods=["GET"])
@require_auth_only
def workspace(user_id):
    """Whether the person signed in is the first user of a workspace nobody has kept yet.

    A claim link signed them in with no email. `unclaimed` says so, and
    `stopsAt` is when the workspace stops unless they add one.
    """
    try:
        state = accounts.unclaimed_of(user_id)
    except Exception:
        logger.exception("[Laptop] could not read the workspace state")
        return jsonify({"error": "Could not read the workspace state."}), 500
    return jsonify({"unclaimed": state is not None, "stopsAt": state["stops_at"] if state else None})


@laptop_bp.route("/keep", methods=["POST"])
@require_auth_only
@limiter.limit("10 per minute;30 per hour")
def keep_workspace(user_id):
    """Give the first user of an unclaimed workspace an email and a password."""
    body = _body()
    try:
        result = accounts.keep(user_id, body.get("email"), body.get("password"), body.get("name"))
    except accounts.ClaimError as exc:
        return jsonify({"error": exc.message}), exc.status
    except Exception:
        logger.exception("[Laptop] could not keep a workspace")
        return jsonify({"error": "Could not save your email. Nothing was changed."}), 500
    return jsonify({"outcome": result["outcome"], "email": result["email"]})


@laptop_bp.route("/claim", methods=["POST"])
@require_auth_only
@limiter.limit("10 per minute;30 per hour")
def claim_laptop(user_id):
    """Take over the workspace a laptop created with no sign-up."""
    body = _body()
    code = body.get("code") if isinstance(body.get("code"), str) else ""
    try:
        result = accounts.claim(user_id, code)
    except accounts.ClaimError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify(result)
