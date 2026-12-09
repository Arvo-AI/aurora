"""Authenticate service requests without exposing the credential to Flask handlers."""
import hmac
import logging

from flask import g, jsonify, request

logger = logging.getLogger(__name__)


def check_internal_service_secret(expected: str, *, exempt: bool):
    # Public webhooks can persist request metadata, so scrub exempt requests too.
    supplied = request.environ.pop("HTTP_X_INTERNAL_SECRET", "")
    g.had_internal_secret_header = bool(supplied)
    verified = bool(expected and supplied and hmac.compare_digest(supplied.encode(), expected.encode()))
    if exempt and not verified:
        request.environ.pop("HTTP_X_USER_ID", None)
        request.environ.pop("HTTP_X_ORG_ID", None)
    if exempt or not expected or verified:
        return None
    logger.warning(
        "Rejected request missing/invalid X-Internal-Secret: %s %s from %s",
        request.method, request.path, request.remote_addr,
    )
    return jsonify({"error": "Forbidden: invalid or missing X-Internal-Secret header"}), 403


def lookup_user_membership(user_id):
    """Read the authoritative membership, preserving the distinction between no account and no org."""
    from utils.db.connection_pool import db_pool
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
        return cursor.fetchone()


def bind_request_organization(audit):
    user_id = request.headers.get("X-User-ID")
    claimed = request.environ.pop("HTTP_X_ORG_ID", None)
    if request.method == "OPTIONS" or not (user_id or claimed):
        return None
    if not user_id:
        return jsonify({"error": "A user is required for organization access"}), 401
    try:
        member = lookup_user_membership(user_id)
    except Exception:
        logger.exception("Unable to verify account membership")
        return jsonify({"error": "Account verification unavailable"}), 503
    if member is None:
        audit(user_id, None, "auth_failed", "unknown_user")
        return jsonify({"error": "Unauthorized - unknown user"}), 401
    actual = member[0]
    if claimed and actual != claimed:
        audit(user_id, actual, "tenant_mismatch", "org_id_mismatch", {"claimed_org": claimed})
        return jsonify({"error": "Forbidden - organization mismatch"}), 403
    g._org_id_resolved = actual or ""
    if actual:
        # Older handlers also read this header. Install the database-verified value.
        request.environ["HTTP_X_ORG_ID"] = actual
    return None
