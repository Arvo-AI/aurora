"""Authenticate service requests without exposing the credential to Flask handlers."""
import logging

from flask import g, jsonify, request

from utils.auth.internal_key import internal_secret_optional, matches_internal_secret, valid_internal_secret

logger = logging.getLogger(__name__)


def check_internal_service_secret(expected: str, *, exempt: bool):
    # Public webhooks can persist request metadata, so scrub exempt requests too.
    supplied = request.environ.pop("HTTP_X_INTERNAL_SECRET", "")
    g.had_internal_secret_header = bool(supplied)
    verified = matches_internal_secret(expected, supplied)
    g.internal_service_verified = verified
    if exempt and not verified:
        request.environ.pop("HTTP_X_USER_ID", None)
        request.environ.pop("HTTP_X_ORG_ID", None)
    # AURORA_ENV=dev with no secret checks nothing, as before. Anywhere else startup has
    # already refused a missing secret, and a request that reaches here without one is refused.
    configured = valid_internal_secret(expected)
    if verified or (exempt and configured) or (not configured and internal_secret_optional()):
        return None
    # A shared chat's path holds its link token: log the route, not the token.
    path = "/chat_api/shared/<redacted>" if request.path.startswith("/chat_api/shared/") else request.path
    logger.warning(
        "Rejected request missing/invalid X-Internal-Secret: %s %s from %s",
        request.method, path, request.remote_addr,
    )
    return jsonify({"error": "Forbidden: invalid or missing X-Internal-Secret header"}), 403


def read_account_state(cursor, user_id):
    cursor.execute("SELECT u.org_id, o.name, COALESCE(u.email_verified, FALSE), "
                   "COALESCE(u.must_change_password, FALSE), u.github_user_id IS NOT NULL "
                   "FROM users u LEFT JOIN organizations o ON o.id=u.org_id WHERE u.id=%s", (user_id,))
    return cursor.fetchone()


def lookup_user_membership(user_id):
    from utils.db.connection_pool import db_pool
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        return read_account_state(cursor, user_id)


def required_account_step(member):
    org, name, verified, change_password, github = member
    if change_password and not github:
        return "change_password"
    if not verified:
        return "verify_email"
    if not org or not name or name.strip().lower() == "default organization":
        return "setup_org"
    return None


# The chat's close reason for an account that is gone. The browser signs out
# on it and does not reconnect; any other refusal it may retry.
ACCOUNT_REMOVED = "Account removed"
ACCOUNT_NOT_READY = "Account setup required"
# The account exists and now belongs elsewhere (it accepted another
# organization's invitation): the browser's session follows it by itself.
ORGANIZATION_CHANGED = "Organization changed"


def _membership_refusal(member, org_id):
    if not member:
        return ACCOUNT_REMOVED
    return ORGANIZATION_CHANGED if member[0] != org_id else None


def account_refusal(user_id, org_id):
    """Why this account may not use the chat, or None when it may."""
    try:
        member = lookup_user_membership(user_id)
    except Exception:
        # Without an answer the account is not let through: a lookup that fails must not open the gate.
        logger.exception("Unable to check account eligibility")
        return ACCOUNT_NOT_READY
    refusal = _membership_refusal(member, org_id)
    if refusal:
        return refusal
    return ACCOUNT_NOT_READY if required_account_step(member) else None


def account_ready(user_id, org_id):
    return account_refusal(user_id, org_id) is None


async def close_when_removed(websocket, user_id, org_id, interval=30.0, lookup=lookup_user_membership,
                             on_gone=lambda: None):
    """End a connection once its user is no longer a member of the organization.

    A connection is checked when it opens and when a message arrives on it, but
    a run that is already streaming sends without either. Closing the socket is
    the one place that stops all of it: every later send fails as it does when
    the browser tab is closed, and the run's results stay in the organization.
    """
    import asyncio

    while True:
        await asyncio.sleep(interval)
        try:
            member = await asyncio.to_thread(lookup, user_id)
        except Exception:
            # No answer is not "removed": a database blip must not end every chat.
            logger.warning("Unable to recheck a chat connection's membership", exc_info=True)
            continue
        refusal = _membership_refusal(member, org_id)
        if refusal:
            on_gone()
            await websocket.close(code=1008, reason=refusal)
            return


# /me refreshes signed browser claims. Each further exception is a step needed
# to complete onboarding, identified by Flask's registered endpoint and method.
_ACCOUNT_HELP = {("GET", "auth.get_current_user"), ("HEAD", "auth.get_current_user"),
                 ("POST", "auth.change_password"), ("POST", "auth.verify_email"),
                 ("POST", "auth.resend_verification")}
_ORG_SETUP = {("POST", "auth.setup_org"), ("GET", "org.my_invitations"),
              ("POST", "org.join_org"), ("POST", "org.decline_invitation")}


def _as_claimed(claimed):
    # A service request that names an organization and no user carries on with that organization.
    if claimed:
        request.environ["HTTP_X_ORG_ID"] = claimed
        g._org_id_resolved = claimed
    return None


def bind_request_organization(audit):
    user_id = request.headers.get("X-User-ID")
    claimed = request.environ.pop("HTTP_X_ORG_ID", None)
    if request.method == "OPTIONS" or not (user_id or claimed):
        return None
    if not user_id:
        return _as_claimed(claimed)
    try:
        member = lookup_user_membership(user_id)
    except Exception:
        # Without a membership answer the request is refused, not served under the organization it named.
        logger.exception("Unable to verify account membership")
        response = jsonify({"error": "Account check is temporarily unavailable. Try again shortly."})
        response.headers["Retry-After"] = "5"
        return response, 503
    if member is None:
        if not claimed:
            return None
        audit(user_id, None, "auth_failed", "unknown_user", {"claimed_org": claimed})
        return jsonify({"error": "Unauthorized - unknown user"}), 401
    actual = member[0]
    if claimed and actual != claimed:
        audit(user_id, actual, "tenant_mismatch", "org_id_mismatch", {"claimed_org": claimed})
        return jsonify({"error": "Forbidden - organization mismatch"}), 403
    step = required_account_step(member)
    route = (request.method, request.endpoint)
    if step and route not in _ACCOUNT_HELP and not (step == "setup_org" and route in _ORG_SETUP):
        return jsonify({"error": "Complete account setup to continue", "required_step": step}), 403
    g._org_id_resolved = actual or ""
    if actual:
        # Older handlers also read this header. Install the database-verified value.
        request.environ["HTTP_X_ORG_ID"] = actual
    return None
