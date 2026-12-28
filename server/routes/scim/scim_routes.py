"""SCIM 2.0 provisioning endpoint (``/scim/v2/Users``), called by an IdP.

There is no session and no user: each request carries the organization's SCIM
bearer token, and the organization is the one that token belongs to. Nothing
in the path, the headers or the body can name another.
"""

import functools
import logging

import psycopg2.errors
from flask import Blueprint, Response, json, request

from services.member_removal import LAST_ADMIN, MemberRemovalRefused, remove_org_member
from utils.auth import saml_sso as sso
from utils.auth import scim_users as scim
from utils.auth.scim_tokens import org_for_token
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
        org_id = org_for_token(cur, token.strip())
        conn.commit()
    return org_id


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
            if (request.content_length or 0) > _MAX_BODY_BYTES:
                return _error(413, "The request body is too large")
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
    return request.get_json(force=True, silent=True)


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


@scim_bp.route("/v2/Users", methods=["POST"])
@scim_endpoint
def create_user(org_id):
    attrs = scim.parse_user(_body())
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        row, created = scim.create_user(cur, org_id, attrs)
        role = sso.new_member_role(cur, org_id) if created else None
        conn.commit()

    user_id = row[0]
    if created:
        try:
            from utils.auth.enforcer import assign_role_to_user

            assign_role_to_user(user_id, role, org_id)
        except Exception:
            logger.warning("[SCIM] Casbin role assignment failed for user=%s", user_id, exc_info=True)
        _audit(org_id, "register", "user", user_id, {})
    else:
        _audit(org_id, "scim_user_linked", "user", user_id, {})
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


def _remove(org_id: str, user_id: str) -> Response | None:
    """Remove the account; a Response when it was refused."""
    try:
        remove_org_member(org_id, user_id)
    except MemberRemovalRefused as refused:
        if refused.code == LAST_ADMIN:
            return _error(409, "The organization's last admin cannot be removed")
        return _not_found()
    _audit(org_id, "remove_member", "organization", org_id, {"target_user_id": user_id})
    return None


@scim_bp.route("/v2/Users/<user_id>", methods=["PATCH"])
@scim_endpoint
def patch_user(org_id, user_id):
    changes = scim.parse_patch(_body())
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        row = scim.get_user(cur, org_id, user_id)
        if not row:
            return _not_found()
        if changes.get("active") is False:
            changed = []
        else:
            row, changed = scim.update_user(cur, org_id, row, changes)
            conn.commit()
            if not row:  # removed by someone else since it was read
                return _not_found()

    # Aurora has no inactive accounts: deactivating one removes it.
    if changes.get("active") is False:
        refused = _remove(org_id, user_id)
        if refused is not None:
            return refused
        return _respond(scim.to_resource(row, _base_url(), active=False))
    if changed:
        _audit(org_id, "scim_user_updated", "user", user_id, {"fields": changed})
    return _respond(scim.to_resource(row, _base_url()))


@scim_bp.route("/v2/Users/<user_id>", methods=["DELETE"])
@scim_endpoint
def delete_user(org_id, user_id):
    refused = _remove(org_id, user_id)
    return refused if refused is not None else _respond(None, 204)
