"""Admin chat audit for the monitor page.

Lists every chat in the org (all users, all channels) with search, filters and
detected issues, and serves a read-only transcript of any one chat. Access follows
the org's conversation-audit rule (``may_audit_chats``: admins, or admins and
editors); everyone else only sees their own chats in the chat UI. There is deliberately
no write endpoint here: an admin reads other users' chats, never posts into them.
"""
import logging
from dataclasses import replace

from flask import Blueprint, jsonify, request

from services.monitor.chat_audit import (
    ChatFilters,
    InvalidFilter,
    filter_error_message,
    get_transcript,
    list_chats,
    list_tool_calls,
    validate_session_id,
)
from utils.auth.rbac_decorators import require_permission
from utils.auth.viewer_run import may_share_chat
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

AUDIT_FORBIDDEN = "Access to the organization's chat history isn't enabled for your role."


def _may_audit(user_id: str, org_id: str) -> bool:
    from utils.auth.viewer_run import may_audit_chats

    return bool(may_audit_chats(user_id, org_id))


def _audit_denied(user_id: str, org_id: str):
    """403 unless the org's conversation-audit rule allows this caller.

    The decorator only checks that the caller is signed in to the org; who may
    audit (admins, or admins and editors) is the org's choice in Settings.
    """
    from utils.auth.viewer_run import may_audit_chats

    if may_audit_chats(user_id, org_id):
        return None
    return jsonify({"error": AUDIT_FORBIDDEN}), 403

chat_audit_bp = Blueprint("monitor_chat_audit", __name__)


@chat_audit_bp.route("/api/monitor/chats", methods=["GET"])
@require_permission("chat", "read")
def list_org_chats(user_id):
    """Query params: period (24h|7d|30d|90d), source, status (completed|failed|in_progress),
    issue (a category or "any"), user (user id), q (full-text over messages), page, per_page.
    """
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization context"}), 403
    try:
        filters = ChatFilters.parse(request.args.to_dict())
    except InvalidFilter as exc:
        return jsonify({"error": filter_error_message(exc)}), 400
    # Everyone gets their own history. Only those who may audit the org's chats
    # see everyone's; for anyone else the owner filter is forced server-side.
    audits = _may_audit(user_id, org_id)
    if not audits:
        filters = replace(filters, owner_id=user_id, user_id=None)

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[CHAT_AUDIT]")
                result = list_chats(cur, org_id, filters)
        for chat in result.get("chats") or []:
            chat["is_own"] = (chat.get("user") or {}).get("id") == user_id
        result["scope"] = "org" if audits else "own"
        return jsonify(result), 200
    except Exception:
        logger.exception("list_org_chats failed")
        return jsonify({"error": "Failed to list chats"}), 500


@chat_audit_bp.route("/api/monitor/chats/<session_id>", methods=["GET"])
@require_permission("chat", "read")
def get_org_chat(user_id, session_id):
    """Read-only transcript of one chat in the caller's org: any chat for those
    who may audit, otherwise only the caller's own (anything else is a 404)."""
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization context"}), 403
    audits = _may_audit(user_id, org_id)
    try:
        validate_session_id(session_id)
    except InvalidFilter as exc:
        return jsonify({"error": filter_error_message(exc)}), 400

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[CHAT_AUDIT]")
                transcript = get_transcript(cur, org_id, session_id)
        chat = transcript.get("chat") if transcript else None
        is_own = bool(user_id) and isinstance(chat, dict) and (chat.get("user") or {}).get("id") == user_id
        if transcript is None or not (audits or is_own):
            return jsonify({"error": "Chat not found"}), 404
        if isinstance(chat, dict):
            # Lets the page offer "Open chat" and sharing on the caller's own chats.
            chat["is_own"] = is_own
            chat["can_share"] = may_share_chat(
                user_id, org_id, (chat.get("user") or {}).get("id"),
                "private" if chat.get("visibility") == "org" else "org",
            )
        return jsonify(transcript), 200
    except Exception:
        logger.exception("get_org_chat failed")
        return jsonify({"error": "Failed to load chat"}), 500


@chat_audit_bp.route("/api/monitor/tool-calls", methods=["GET"])
@require_permission("chat", "read")
def list_org_tool_calls(user_id):
    """Recorded tool calls across the org (any status), newest first.

    Query params: period, status (failed|succeeded|running|all), issue (a
    category or "any"; implies failed), source, user, tool, q (matches the
    redacted tool, command and reason), page, per_page (<= 100).
    """
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization context"}), 403
    denied = _audit_denied(user_id, org_id)
    if denied:
        return denied
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[CHAT_AUDIT]")
                result = list_tool_calls(cur, org_id, request.args.to_dict())
        return jsonify(result), 200
    except InvalidFilter as exc:
        return jsonify({"error": filter_error_message(exc)}), 400
    except Exception:
        logger.exception("list_org_tool_calls failed")
        return jsonify({"error": "Failed to list tool calls"}), 500
