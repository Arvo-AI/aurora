"""Admin routes for RBAC user and role management.

All endpoints require the ``(users, manage)`` permission (admin-only).
"""

from routes.audit_routes import record_audit_event

import logging

import bcrypt
import psycopg2.errors
from flask import Blueprint, request, jsonify
import uuid as _uuid
from datetime import datetime, timedelta, timezone

from services.actions.ownership import reassign_actions_to_admin
from services.connectors.ownership import reassign_connectors_to_admin
from services.laptop import store as laptop_store
from utils.auth.rbac_decorators import require_permission
from utils.auth.enforcer import (
    assign_role_to_user,
    get_enforcer,
    get_user_roles_in_org,
    increment_policy_version,
    reload_if_stale,
    remove_role_from_user,
    revoke_role_from_user,
)
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.auth.service_tokens import revoke_member_mcp_tokens
from utils.db.db_utils import connect_to_db_as_user
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)
_LOG_PREFIX = "[Admin]"

admin_bp = Blueprint("admin", __name__, url_prefix="/api/admin")

from utils.auth import VALID_ROLES, normalize_email


@admin_bp.route("/users", methods=["GET"])
@require_permission("users", "manage")
def list_users(user_id):
    """List users within the caller's org."""
    org_id = get_org_id_from_request()
    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            # No RLS needed — users not RLS-protected
            cur.execute(
                "SELECT id, email, name, role, created_at FROM users WHERE org_id = %s ORDER BY created_at",
                (org_id,),
            )
            rows = cur.fetchall()
        return jsonify([
            {
                "id": r[0],
                "email": r[1],
                "name": r[2],
                "role": r[3] or "viewer",
                "created_at": r[4].isoformat() if r[4] else None,
            }
            for r in rows
        ]), 200
    finally:
        conn.close()


@admin_bp.route("/users", methods=["POST"])
@require_permission("users", "manage")
def create_user(user_id):
    """Add a user to this org.

    If the email doesn't exist yet, creates a new account with the given
    password.  If the email already exists, creates an invitation that the
    user must accept themselves (the user's data is never moved without
    their consent).
    """
    data = request.get_json(silent=True) or {}
    email = normalize_email(data.get("email"))
    password = data.get("password") or ""
    name = (data.get("name") or "").strip()
    role = (data.get("role") or "viewer").strip().lower()
    check_only = data.get("check_only", False)

    if not email:
        return jsonify({"error": "Email is required"}), 400
    if role not in VALID_ROLES:
        return jsonify({"error": f"Invalid role. Must be one of: {', '.join(sorted(VALID_ROLES))}"}), 400

    org_id = get_org_id_from_request()

    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix=_LOG_PREFIX)

            # Normalized comparison so "add user" finds an existing mixed-case
            # account instead of inserting a second row for the same person.
            # Ordered so a legacy duplicate pair resolves predictably (oldest
            # first) rather than by arbitrary row order.
            cur.execute(
                "SELECT id, email, name, org_id FROM users WHERE LOWER(email) = %s "
                "ORDER BY created_at ASC LIMIT 1",
                (email,),
            )
            existing = cur.fetchone()

            # Step 1: Dry-run check used by the 2-step "Add Member" dialog.
            # The frontend sends check_only=true first to decide whether to
            # show the "invite existing user" flow or the "create new account" form.
            if check_only:
                return jsonify({"exists": existing is not None}), 200

            # --- Branch A: user already has an account ---
            # Don't migrate them automatically — create an invitation instead.
            # They must accept it themselves from their org settings.
            if existing:
                target_id, target_email, target_name, target_org_id = existing

                if target_org_id == org_id:
                    return jsonify({"error": "This user is already a member of your organization"}), 409

                # Expire any stale invitations, then check for an active one.
                # Matched on the normalized email: org_routes stores invitations
                # lowercased, so comparing a legacy mixed-case users.email here
                # would miss a pending row and then hit the unique constraint.
                cur.execute(
                    """UPDATE org_invitations SET status = 'expired'
                       WHERE org_id = %s AND LOWER(email) = %s AND status = 'pending'
                         AND expires_at IS NOT NULL AND expires_at <= NOW()""",
                    (org_id, email),
                )
                cur.execute(
                    "SELECT id FROM org_invitations WHERE org_id = %s AND LOWER(email) = %s AND status = 'pending'",
                    (org_id, email),
                )
                if cur.fetchone():
                    return jsonify({"error": "An invitation for this user is already pending"}), 409

                # Clear old cancelled/declined/expired rows to avoid unique constraint
                cur.execute(
                    """DELETE FROM org_invitations
                       WHERE org_id = %s AND LOWER(email) = %s AND status IN ('cancelled', 'declined', 'expired')""",
                    (org_id, email),
                )

                from utils.hooks import get_hook
                cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s", (org_id,))
                _cnt = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM org_invitations WHERE org_id = %s AND status = 'pending'", (org_id,))
                _cnt += cur.fetchone()[0]
                allowed, msg = get_hook("before_add_member")(org_id, _cnt)
                if not allowed:
                    return jsonify({"error": msg or "Seat limit reached"}), 403

                invitation_id = str(_uuid.uuid4())
                expires_at = datetime.now(timezone.utc) + timedelta(days=7)

                cur.execute(
                    """INSERT INTO org_invitations (id, org_id, email, role, invited_by, status, expires_at)
                       VALUES (%s, %s, %s, %s, %s, 'pending', %s)
                       RETURNING id""",
                    (invitation_id, org_id, email, role, user_id, expires_at),
                )
                conn.commit()

                logger.info("Admin %s created invitation %s for existing user %s (%s) to join org %s",
                            sanitize(user_id), invitation_id, sanitize(target_id),
                            sanitize(target_email), sanitize(org_id))
                record_audit_event(org_id, user_id, "create_invitation", "user", target_id,
                                   {"email": target_email, "role": role, "invitation_id": invitation_id}, request)
                return jsonify({
                    "invited": True,
                    "invitation_id": invitation_id,
                    "email": target_email,
                    "name": target_name,
                    "message": f"An invitation has been created for {target_name or target_email}. "
                               "They will need to accept it to join your organization.",
                }), 201

            # --- Branch B: no account with this email ---
            # Create a brand-new user directly in this org.
            if not password:
                return jsonify({"error": "Password is required when creating a new account"}), 400
            if len(password) < 8:
                return jsonify({"error": "Password must be at least 8 characters"}), 400

            from utils.hooks import get_hook
            cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s", (org_id,))
            _cnt = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM org_invitations WHERE org_id = %s AND status = 'pending'", (org_id,))
            _cnt += cur.fetchone()[0]
            allowed, msg = get_hook("before_add_member")(org_id, _cnt)
            if not allowed:
                return jsonify({"error": msg or "Seat limit reached"}), 403

            password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

            try:
                cur.execute(
                    """INSERT INTO users (email, password_hash, name, role, org_id, must_change_password, created_at)
                       VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                       RETURNING id, email, name, role, created_at""",
                    (email, password_hash, name or None, role, org_id),
                )
                row = cur.fetchone()
            except psycopg2.errors.UniqueViolation:
                conn.rollback()
                return jsonify({"error": "A user with this email already exists"}), 409
        conn.commit()

        # Assign the new user's role in Casbin (RBAC policy engine)
        new_user_id = row[0]
        get_hook("after_user_created")(new_user_id, org_id, email, "admin", False)
        try:
            from utils.auth.enforcer import assign_role_to_user
            if org_id:
                assign_role_to_user(new_user_id, role, org_id)
            else:
                enforcer = get_enforcer()
                enforcer.add_grouping_policy(new_user_id, role, "*")
                enforcer.save_policy()
        except Exception as casbin_err:
            logger.warning("Failed to assign Casbin role for %s: %s", new_user_id, casbin_err)

        logger.info("Admin %s created user %s (%s) with role '%s'", sanitize(user_id), sanitize(new_user_id), sanitize(email), sanitize(role))
        record_audit_event(org_id or "", user_id, "create_user", "user", new_user_id,
                           {"email": email, "role": role}, request)
        return jsonify({
            "id": row[0],
            "email": row[1],
            "name": row[2],
            "role": row[3] or "viewer",
            "created_at": row[4].isoformat() if row[4] else None,
        }), 201
    finally:
        conn.close()


@admin_bp.route("/users/<target_user_id>/roles", methods=["GET"])
@require_permission("users", "manage")
def get_user_roles(user_id, target_user_id):
    """Get the roles assigned to a specific user."""
    org_id = get_org_id_from_request()

    # Verify target user belongs to the caller's org
    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            # No RLS needed — users not RLS-protected
            cur.execute("SELECT 1 FROM users WHERE id = %s AND org_id IS NOT DISTINCT FROM %s", (target_user_id, org_id))
            if not cur.fetchone():
                return jsonify({"error": "User not found in this organization"}), 404
    finally:
        conn.close()

    if org_id:
        roles = get_user_roles_in_org(target_user_id, org_id)
    else:
        reload_if_stale()
        enforcer = get_enforcer()
        roles = enforcer.get_roles_for_user(target_user_id)
    return jsonify({"user_id": target_user_id, "roles": roles}), 200


@admin_bp.route("/users/<target_user_id>/roles", methods=["POST"])
@require_permission("users", "manage")
def assign_role(user_id, target_user_id):
    """Assign a role to a user.

    Body: ``{ "role": "editor" }``
    """
    data = request.get_json(silent=True) or {}
    role = data.get("role", "").strip().lower()

    if role not in VALID_ROLES:
        return jsonify({"error": f"Invalid role. Must be one of: {', '.join(sorted(VALID_ROLES))}"}), 400

    org_id = get_org_id_from_request()

    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            # No RLS needed — users not RLS-protected
            cur.execute("SELECT 1 FROM users WHERE id = %s AND org_id IS NOT DISTINCT FROM %s", (target_user_id, org_id))
            if not cur.fetchone():
                return jsonify({"error": "Target user not found in this organization"}), 404
    finally:
        conn.close()

    if org_id:
        assign_role_to_user(target_user_id, role, org_id)
    else:
        reload_if_stale()
        enforcer = get_enforcer()
        current_roles = enforcer.get_roles_for_user(target_user_id)
        for old_role in current_roles:
            enforcer.remove_grouping_policy(target_user_id, old_role)
        enforcer.add_grouping_policy(target_user_id, role)
        enforcer.save_policy()
        increment_policy_version()

    # Keep the convenience column in sync
    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix=_LOG_PREFIX)
            cur.execute("UPDATE users SET role = %s WHERE id = %s AND org_id IS NOT DISTINCT FROM %s", (role, target_user_id, org_id))
        conn.commit()
    finally:
        conn.close()

    # A role that cannot connect a laptop keeps none.
    laptop_store.revoke_if_demoted(target_user_id, org_id)

    logger.info("User %s assigned role '%s' by admin %s", sanitize(target_user_id), sanitize(role), sanitize(user_id))
    record_audit_event(org_id or "", user_id, "assign_role", "user", target_user_id, {"role": role}, request)
    return jsonify({"user_id": target_user_id, "role": role}), 200


@admin_bp.route("/users/<target_user_id>/roles/<role>", methods=["DELETE"])
@require_permission("users", "manage")
def revoke_role(user_id, target_user_id, role):
    """Revoke a specific role from a user, falling back to viewer."""
    role = role.strip().lower()
    if role not in VALID_ROLES:
        return jsonify({"error": f"Invalid role. Must be one of: {', '.join(sorted(VALID_ROLES))}"}), 400

    org_id = get_org_id_from_request()

    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            # No RLS needed — users not RLS-protected
            cur.execute("SELECT 1 FROM users WHERE id = %s AND org_id IS NOT DISTINCT FROM %s", (target_user_id, org_id))
            if not cur.fetchone():
                return jsonify({"error": "Target user not found in this organization"}), 404
    finally:
        conn.close()

    if org_id:
        fallback_role = revoke_role_from_user(target_user_id, role, org_id)
    else:
        reload_if_stale()
        enforcer = get_enforcer()
        enforcer.remove_grouping_policy(target_user_id, role)
        remaining = enforcer.get_roles_for_user(target_user_id)
        if not remaining:
            enforcer.add_grouping_policy(target_user_id, "viewer")
        enforcer.save_policy()
        increment_policy_version()
        fallback_role = (enforcer.get_roles_for_user(target_user_id) or ["viewer"])[0]

    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix=_LOG_PREFIX)
            cur.execute("UPDATE users SET role = %s WHERE id = %s AND org_id IS NOT DISTINCT FROM %s", (fallback_role, target_user_id, org_id))
        conn.commit()
    finally:
        conn.close()

    # A role that cannot connect a laptop keeps none.
    laptop_store.revoke_if_demoted(target_user_id, org_id)

    logger.info("Role '%s' revoked from user %s by admin %s (now: %s)",
                sanitize(role), sanitize(target_user_id), sanitize(user_id), sanitize(fallback_role))
    record_audit_event(org_id or "", user_id, "revoke_role", "user", target_user_id, {"revoked_role": role, "new_role": fallback_role}, request)
    return jsonify({"user_id": target_user_id, "role": fallback_role}), 200


@admin_bp.route("/users/<target_user_id>", methods=["DELETE"])
@require_permission("users", "manage")
def delete_user(user_id, target_user_id):
    """Permanently delete a user from the organization."""
    if user_id == target_user_id:
        return jsonify({"error": "Cannot delete your own account"}), 400

    org_id = get_org_id_from_request()
    conn = connect_to_db_as_user()
    try:
        with conn.cursor() as cur:
            # Pin RLS to the request org. The header can differ from users.org_id,
            # and reassignment filters on that same org_id.
            set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)

            cur.execute(
                "SELECT id, email FROM users WHERE id = %s AND org_id IS NOT DISTINCT FROM %s",
                (target_user_id, org_id),
            )
            target = cur.fetchone()
            if not target:
                return jsonify({"error": "User not found in this organization"}), 404

            target_email = target[1]

            # Actions run as created_by; connectors are the org's credentials.
            # Move both before the user row disappears.
            if org_id:
                reassign_actions_to_admin(cur, org_id, target_user_id)
                reassign_connectors_to_admin(cur, org_id, target_user_id)
                # Their laptops are their own logins: they do not pass to an admin.
                laptop_store.revoke_user_installs(cur, org_id, target_user_id)
                revoke_member_mcp_tokens(cur, target_user_id, org_id)

            # Clear FK references and user-scoped data. Connector rows are
            # reassigned above — deleting them would drop the org's credentials.
            cur.execute("DELETE FROM org_invitations WHERE invited_by = %s", (target_user_id,))
            cur.execute("UPDATE organizations SET created_by = NULL WHERE created_by = %s", (target_user_id,))
            for tbl in (
                "user_manual_vms",
                "user_preferences", "rca_notification_emails", "rca_notification_phones",
                # Personal memory is the person's own. It does not pass to an admin.
                "user_memories",
            ):
                cur.execute(f"DELETE FROM {tbl} WHERE user_id = %s", (target_user_id,))

            cur.execute(
                "DELETE FROM users WHERE id = %s AND org_id IS NOT DISTINCT FROM %s",
                (target_user_id, org_id),
            )
        conn.commit()
    finally:
        conn.close()

    try:
        if org_id:
            roles = get_user_roles_in_org(target_user_id, org_id)
            for r in roles:
                remove_role_from_user(target_user_id, r, org_id)
        else:
            reload_if_stale()
            enforcer = get_enforcer()
            roles = enforcer.get_roles_for_user(target_user_id)
            for r in roles:
                enforcer.remove_grouping_policy(target_user_id, r)
            enforcer.save_policy()
            increment_policy_version()
    except Exception as casbin_err:
        logger.warning("Failed to clean up Casbin policies for deleted user %s: %s",
                        target_user_id, casbin_err)

    logger.info("Admin %s deleted user %s (%s)", sanitize(user_id), sanitize(target_user_id), sanitize(target_email))
    record_audit_event(org_id or "", user_id, "delete_user", "user", target_user_id, {"email": target_email}, request)
    return jsonify({"message": "User deleted", "id": target_user_id}), 200
