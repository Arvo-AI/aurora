"""Chat reading ("Dynamic alerting"): the slider's API and what Aurora noticed.

Everything else the Monitoring page used to serve (checks, questions) is gone;
a monitor is an ordinary scheduled Action now (routes/actions).
"""
import logging

from flask import jsonify, request

from services.detection import chat_intake_enabled, chat_memory, chat_signals
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.connection_pool import db_pool

from . import detection_bp

logger = logging.getLogger(__name__)

_ERR_INTERNAL = "Internal server error"
_ERR_LEVEL = "level must be one of: off, listen, sure, free"
_ERR_NO_ORG = "No organization"


def _slack_team_id(user_id: str):
    """The workspace this org's Slack is connected to, or None."""
    from utils.auth.stateless_auth import get_credentials_from_db

    try:
        return (get_credentials_from_db(user_id, "slack") or {}).get("team_id")
    except Exception:
        logger.exception("[Detection] Could not read the Slack workspace")
        return None


def _is_admin(user_id: str, org_id: str) -> bool:
    from utils.auth import ROLE_ADMIN
    from utils.auth.enforcer import get_user_roles_in_org

    return ROLE_ADMIN in get_user_roles_in_org(user_id, org_id)


@detection_bp.route("/reports", methods=["GET"])
@require_permission("detection_checks", "read")
def get_reports(user_id):
    """The slider, the channels Aurora is in with the level each ends up at, and what it noticed."""
    off = {"enabled": False, "reports": [], "channels": [],
           "can_set_level": False, "level": chat_signals.LEVEL_OFF}
    if not chat_intake_enabled():
        return jsonify(off)
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:reports]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            cur.execute(
                "SELECT 1 FROM slack_channels WHERE org_id = %s AND provider = 'slack' LIMIT 1", (org_id,),
            )
            if cur.fetchone() is None:
                # No Slack here: there is nothing to set and nothing to show.
                return jsonify(off)
            company = chat_signals.company_level(org_id)
            chat_memory.sync(cur, org_id)
            conn.commit()
            reports = chat_signals.list_reports(cur, org_id)
            channels = chat_signals.list_channels(cur, org_id, _slack_team_id(user_id), company)
    except Exception:
        logger.exception("[Detection] Failed to list chat reports")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({
        "enabled": True, "reports": reports, "channels": channels, "level": company,
        "can_set_level": _is_admin(user_id, org_id),
    })


@detection_bp.route("/chat-level", methods=["POST"])
@require_permission("detection_checks", "write")
def set_chat_level(user_id):
    """Move the slider: what Aurora does in every public channel. Admins only."""
    if not chat_intake_enabled():
        return jsonify({"error": "Reading chat is turned off on this install"}), 404
    body = request.get_json(silent=True)
    level = body.get("level") if isinstance(body, dict) else None
    if not isinstance(level, str) or level not in chat_signals.LEVELS:
        return jsonify({"error": _ERR_LEVEL}), 400
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:level]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            if not _is_admin(user_id, org_id):
                # Choosing that every channel is read is a decision for the org, not one editor.
                return jsonify({"error": "Only an admin can change this"}), 403
        if not chat_signals.set_company_level(org_id, level):
            return jsonify({"error": _ERR_INTERNAL}), 500
        if level != chat_signals.LEVEL_OFF:
            # So that "be quieter in #x", said to Aurora, has somewhere to be written.
            chat_memory.ensure_section(user_id, org_id)
    except Exception:
        logger.exception("[Detection] Failed to set the company chat level")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({"status": "ok", "level": level})
