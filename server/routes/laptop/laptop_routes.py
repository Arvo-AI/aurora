"""Laptops, as a signed-in person sees them: list, connect, disconnect, claim."""

import logging

from flask import Blueprint, jsonify, request

from services.laptop import accounts, channel, runner_enabled, store
from services.laptop.routing import runnable_tools, scoped_accounts
from utils.auth.rbac_decorators import require_auth_only, require_permission
from utils.auth.stateless_auth import get_org_id_from_request
from utils.web.limiter_ext import limiter

logger = logging.getLogger(__name__)

laptop_bp = Blueprint("laptop", __name__, url_prefix="/api/laptops")


def _row(install, live: set) -> dict:
    inventory = install.inventory if isinstance(install.inventory, dict) else {}
    runnable = runnable_tools(inventory)
    return {
        "id": install.id,
        "name": install.name or "laptop",
        "online": install.id in live,
        "lastSeenAt": install.last_seen_at.isoformat() if install.last_seen_at else None,
        "connectedAt": install.created_at.isoformat() if install.created_at else None,
        "cliVersion": install.cli_version,
        "platform": install.platform,
        "programs": [
            {"program": program,
             "inScope": [str(a.get("name") or "") for a in scoped_accounts(tool)]}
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
    return jsonify({"enabled": runner_enabled(), "laptops": [_row(i, live) for i in installs]})


@laptop_bp.route("", methods=["POST"])
@require_permission("connectors", "write")
@limiter.limit("5 per minute;20 per hour")
def connect_laptop(user_id):
    """Mint a token for a laptop that joins this org: `aurora setup --token <token>`."""
    if not runner_enabled():
        return jsonify({"error": "The laptop runner is turned off on this install."}), 404
    org_id = get_org_id_from_request()
    body = request.get_json(silent=True) or {}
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


@laptop_bp.route("/claim", methods=["POST"])
@require_auth_only
@limiter.limit("10 per minute;30 per hour")
def claim_laptop(user_id):
    """Take over the workspace a laptop created with no sign-up."""
    body = request.get_json(silent=True) or {}
    code = body.get("code") if isinstance(body.get("code"), str) else ""
    try:
        result = accounts.claim(user_id, code)
    except accounts.ClaimError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify(result)
