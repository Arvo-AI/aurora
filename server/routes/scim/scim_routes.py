"""SCIM 2.0 provisioning endpoint (``/scim/v2/Users``), called by an IdP.

There is no session and no user: each request carries the organization's SCIM
bearer token, and the organization is the one that token belongs to. Nothing
in the path, the headers or the body can name another.
"""

import functools
import logging

import psycopg2.errors
from flask import Blueprint, Response, g, json, request

from services.member_removal import LAST_ADMIN, MemberRemovalRefused, remove_org_member
from utils.auth import saml_sso as sso
from utils.auth import scim_users as scim
from utils.auth.scim_tokens import hold_token, org_for_token
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

scim_bp = Blueprint("scim", __name__, url_prefix="/scim")

_MAX_BODY_BYTES = 64 * 1024


def _respond(body: dict | None, status: int = 200) -> Response:
    if body is None:
        return Response(status=status)
    return Response(json.dumps(body), status=status, mimetype="application/scim+json")


def _error(status: int, detail: str, scim_type: str | None = None) -> Response:
    return _respond(scim.error_body(status, detail, scim_type), status)


def _not_found() -> Response:
    return _error(404, "User not found")


def _base_url() -> str:
    return sso.public_backend_url().rstrip("/") + "/scim/v2"


def _token_org() -> str | None:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        found = org_for_token(cur, token.strip())
        conn.commit()
    if not found:
        return None
    g.scim_token_digest = found[1]
    return found[0]


def _still_on(cur, org_id: str) -> None:
    """Hold this request's token valid for its write, or refuse the write.

    The token was checked on another connection before the handler ran, and
    before the body was read: a caller can hold the request open there while
    an admin replaces the token or turns SCIM off. Turning it off also clears
    the IdP's names, and this write would put them back. The lock makes either
    wait for this transaction.
    """
    if not hold_token(cur, org_id, g.scim_token_digest):
        raise scim.ScimError(401, "A valid SCIM bearer token is required")


def scim_endpoint(handler):
    """Authenticate by SCIM token, then answer every outcome as a SCIM response."""

    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        try:
            org_id = _token_org()
            if not org_id:
                response = _error(401, "A valid SCIM bearer token is required")
                response.headers["WWW-Authenticate"] = "Bearer"
                return response
            return handler(org_id, *args, **kwargs)
        except scim.ScimError as refusal:
            return _error(refusal.status, refusal.detail, refusal.scim_type)
        except psycopg2.errors.UniqueViolation:
            # Two requests for the same person raced; the IdP retries and finds them.
            return _error(409, "A user with this userName or email already exists", "uniqueness")
        except Exception:
            logger.exception("[SCIM] request failed: %s %s", request.method, sanitize(request.path))
            return _error(500, "Internal error")

    return wrapper


def _body():
    """The JSON body, or None. Counted as it is read: a chunked request declares no length."""
    raw = request.stream.read(_MAX_BODY_BYTES + 1)
    if len(raw) > _MAX_BODY_BYTES:
        raise scim.ScimError(413, "The request body is too large")
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _audit(org_id, action, resource_type, resource_id, detail):
    try:
        from routes.audit_routes import record_audit_event

        # No user acts in a SCIM request; the detail says where it came from.
        record_audit_event(org_id, "", action, resource_type, resource_id, {"via": "scim", **detail}, request)
    except Exception:
        logger.warning("[SCIM] audit event failed", exc_info=True)


@scim_bp.route("/v2/Users", methods=["GET"])
@scim_endpoint
def list_users(org_id):
    flt = scim.parse_filter(request.args.get("filter"))
    start_index, count = scim.page_bounds(request.args.get("startIndex"), request.args.get("count"))
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        total, rows = scim.find_users(cur, org_id, flt, start_index, count)
    return _respond(scim.list_response(rows, total, start_index, _base_url()))


def _create_with_role(conn, cur, org_id: str, attrs: dict):
    """Create or adopt, and commit; a new account gets its role before it is committed.

    An account without a role is refused everywhere, and nothing later would
    repair it. With the insert still uncommitted, a failure rolls the account
    back: the IdP is told it failed and its retry starts clean, and no other
    request ever saw the account.
    """
    from services.member_roles import permissions_follow_row
    from utils.auth.enforcer import assign_role_to_user

    row, created = scim.create_user(cur, org_id, attrs)
    if not created:
        conn.commit()
        return row, False
    # The role the account was inserted with, not the default read again: an
    # admin changing the default in between would leave the two disagreeing.
    cur.execute("SELECT role FROM users WHERE id = %s AND org_id = %s", (row[0], org_id))
    role = cur.fetchone()[0]
    try:
        assign_role_to_user(row[0], role, org_id)
        conn.commit()
    except Exception:
        conn.rollback()
        # The role may have been written, by a half-failed assignment or
        # before a failed commit; the account does not exist.
        permissions_follow_row(org_id, row[0], granted=role)
        raise
    return row, True


@scim_bp.route("/v2/Users", methods=["POST"])
@scim_endpoint
def create_user(org_id):
    attrs = scim.parse_user(_body())
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        try:
            _still_on(cur, org_id)
            row, created = _create_with_role(conn, cur, org_id, attrs)
        except Exception:
            conn.rollback()
            raise

    user_id = row[0]
    _audit(org_id, "register" if created else "scim_user_linked", "user", user_id, {"email": row[1]})
    response = _respond(scim.to_resource(row, _base_url()), 201)
    response.headers["Location"] = f"{_base_url()}/Users/{user_id}"
    return response


@scim_bp.route("/v2/Users/<user_id>", methods=["GET"])
@scim_endpoint
def get_user(org_id, user_id):
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        row = scim.get_user(cur, org_id, user_id)
    if not row:
        return _not_found()
    return _respond(scim.to_resource(row, _base_url()))


def _remove(org_id: str, user_id: str, row=None) -> Response | None:
    """Remove the account; a Response when it was refused."""
    if row is None:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            row = scim.get_user(cur, org_id, user_id)
        if not row:
            return _not_found()
    try:
        remove_org_member(org_id, user_id, before=lambda cur: _still_on(cur, org_id))
    except MemberRemovalRefused as refused:
        if refused.code == LAST_ADMIN:
            return _error(409, "The organization's last admin cannot be removed")
        return _not_found()
    # The id names nobody once the account is gone, so the email is kept too.
    _audit(org_id, "remove_member", "organization", org_id, {"target_user_id": user_id, "email": row[1]})
    return None


def _change(org_id: str, user_id: str, changes: dict) -> Response:
    """Apply the attributes a PATCH or a PUT sets."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        row = scim.get_user(cur, org_id, user_id)
        if not row:
            return _not_found()
        if changes.get("active") is False:
            changed = []
        else:
            _still_on(cur, org_id)
            row, changed = scim.update_user(cur, org_id, row, changes)
            conn.commit()
            if not row:  # removed by someone else since it was read
                return _not_found()

    # Aurora has no inactive accounts: deactivating one removes it.
    if changes.get("active") is False:
        refused = _remove(org_id, user_id, row)
        if refused is not None:
            return refused
        return _respond(scim.to_resource(row, _base_url(), active=False))
    if changed:
        _audit(org_id, "scim_user_updated", "user", user_id, {"fields": changed, "email": row[1]})
    return _respond(scim.to_resource(row, _base_url()))


@scim_bp.route("/v2/Users/<user_id>", methods=["PATCH"])
@scim_endpoint
def patch_user(org_id, user_id):
    return _change(org_id, user_id, scim.parse_patch(_body()))


@scim_bp.route("/v2/Users/<user_id>", methods=["PUT"])
@scim_endpoint
def replace_user(org_id, user_id):
    """The whole user at once, which is how authentik and Okta's custom apps
    deactivate (Entra patches). An attribute left out is one the user no longer
    has: of what Aurora keeps, only ``externalId`` can be absent."""
    return _change(org_id, user_id, {"external_id": None, **scim.parse_user(_body())})


@scim_bp.route("/v2/Users/<user_id>", methods=["DELETE"])
@scim_endpoint
def delete_user(org_id, user_id):
    refused = _remove(org_id, user_id)
    return refused if refused is not None else _respond(None, 204)
