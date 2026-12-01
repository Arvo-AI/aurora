"""Connect a PostgreSQL database for Aurora to read.

One database per org. What Aurora may do with it is decided in
connectors/postgres_connector/client.py: read-only, one statement, bounded.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request

from chat.backend.agent.tools.mcp_tools import clear_credentials_cache
from connectors.postgres_connector.client import CONNECT_PROBLEMS, PROVIDER, read_settings, try_probe
from utils.auth.rbac_decorators import require_permission
from utils.auth.token_management import get_token_data, store_tokens_in_db
from utils.log_sanitizer import sanitize
from utils.secrets.secret_ref_utils import delete_user_secret

logger = logging.getLogger(__name__)

postgres_bp = Blueprint("postgres", __name__)

_SHOWN = ("name", "host", "port", "database", "user", "sslmode")


def _stored(user_id: str) -> Optional[Dict[str, Any]]:
    try:
        return get_token_data(user_id, PROVIDER) or None
    except Exception:
        logger.exception("[POSTGRES] Could not read the stored connection")
        return None


def _public(settings: Dict[str, Any]) -> Dict[str, Any]:
    """What may leave the server: never the password."""
    shown = {key: settings.get(key) for key in _SHOWN}
    shown["serverVersion"] = settings.get("server_version") or ""
    shown["canWrite"] = bool(settings.get("can_write"))
    shown["validatedAt"] = settings.get("validated_at")
    return shown


@postgres_bp.route("/connect", methods=["POST"])
@require_permission("connectors", "write")
def connect(user_id):
    payload = request.get_json(force=True, silent=True) or {}
    settings, wrong = read_settings(payload)
    if settings is None:
        return jsonify({"error": wrong}), 400
    # Told which kind of problem it was, and worded here: what a database says
    # about a failed connection does not go into a web response.
    found, problem = try_probe(settings)
    if found is None:
        return jsonify({"error": CONNECT_PROBLEMS[problem]}), 400

    settings.update(found)
    settings["validated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        # A person connected it, whether for the first time or in place of another
        # database: either way there is something new for discovery to read.
        store_tokens_in_db(user_id, settings, PROVIDER, schedule_prediscovery=True)
    except Exception:
        logger.exception("[POSTGRES] Failed to store the connection")
        return jsonify({"error": "Failed to store the database connection."}), 500
    clear_credentials_cache(user_id)
    logger.info("[POSTGRES] User %s connected a database", sanitize(user_id))
    return jsonify({"success": True, **_public(settings)})


@postgres_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    settings = _stored(user_id)
    if not settings or not settings.get("host"):
        return jsonify({"connected": False})
    return jsonify({"connected": True, **_public(settings)})


@postgres_bp.route("/disconnect", methods=["DELETE", "POST"])
@require_permission("connectors", "write")
def disconnect(user_id):
    try:
        vault_ok, rows = delete_user_secret(user_id, PROVIDER)
        clear_credentials_cache(user_id)
        if not vault_ok:
            # Saying "disconnected" while the stored connection is still there would
            # leave Aurora reading a database someone believes they took away.
            logger.warning("[POSTGRES] The stored connection could not be removed")
            return jsonify({"error": "The database connection could not be removed. Try again."}), 500
        return jsonify({"success": True, "message": "Database disconnected", "tokensDeleted": rows})
    except Exception:
        logger.exception("[POSTGRES] Failed to disconnect")
        return jsonify({"error": "Failed to disconnect the database."}), 500
