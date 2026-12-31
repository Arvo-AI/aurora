"""Changing a member's role.

A role lives in two places: the permission store (Casbin), which decides what
the member may do, and ``users.role``, which the rest of Aurora reads. This is
the one place that writes both, so they cannot be left disagreeing.
"""

import logging

from utils.auth.enforcer import assign_role_to_user, get_user_roles_in_org, remove_role_from_user
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)


class LastAdmin(Exception):
    """The change would leave the organization without an admin."""


def other_admins(cursor, org_id: str, user_id: str) -> int:
    """How many admins the organization has besides this member, with its admins locked.

    The lock is what makes the count hold: two changes at once (two removals,
    two admins demoting each other) would each count the other and leave no
    admin. Held until the caller's transaction ends. An admin counts when the
    role column and the permission store both say so: one the store does not
    know could not manage the organization.
    """
    cursor.execute(
        "SELECT id FROM users WHERE org_id = %s AND role = 'admin' ORDER BY id FOR UPDATE",
        (org_id,),
    )
    return sum(
        1 for (admin_id,) in cursor.fetchall()
        if admin_id != user_id and "admin" in get_user_roles_in_org(admin_id, org_id)
    )


def is_admin(column_role, user_id: str, org_id: str) -> bool:
    """Admin by the role column or by the permission store: either one is enough to lose."""
    return column_role == "admin" or "admin" in get_user_roles_in_org(user_id, org_id)


def lock_for_role_change(cur, org_id: str, user_id: str, *, keeps_admin: bool) -> bool:
    """Lock the member's row ahead of a role change; False when they are not in the organization.

    Raises ``LastAdmin`` when the change would take the role from the
    organization's only admin. The locks last until the caller's transaction
    ends; the pool rolls back a connection that is given back uncommitted.
    """
    # Admins first, then the member: the order member removal locks in.
    others = None if keeps_admin else other_admins(cur, org_id, user_id)
    cur.execute("SELECT role FROM users WHERE id = %s AND org_id = %s FOR UPDATE", (user_id, org_id))
    row = cur.fetchone()
    if row and others == 0 and is_admin(row[0], user_id, org_id):
        raise LastAdmin()
    return row is not None


def change_member_role(org_id: str, target_user_id: str, change, *, keeps_admin: bool) -> str | None:
    """Apply ``change`` to the member's permissions and record the role it returns.

    ``change`` does the permission-store part and returns the role the member
    now holds. Returns that role, or None when the member is not in the
    organization. ``keeps_admin`` says whether the member is an admin after the
    change; when not, the organization's last admin is refused with
    ``LastAdmin``.

    The member's row is locked from before the permissions change until the
    role column is committed. Anything that decides by the member's role and
    locks the row too (an identity provider changing an admin's email, the
    last-admin check on removal) therefore sees the role from before the
    change or from after it, never half of it. If recording the role fails,
    the permissions are put back to what the row says.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        # No RLS needed — users not RLS-protected
        if not lock_for_role_change(cur, org_id, target_user_id, keeps_admin=keeps_admin):
            conn.rollback()
            return None
        try:
            role = change()
            cur.execute(
                "UPDATE users SET role = %s WHERE id = %s AND org_id = %s",
                (role, target_user_id, org_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            permissions_follow_row(org_id, target_user_id)
            raise
        return role


def permissions_follow_row(org_id: str, user_id: str, granted: str | None = None) -> None:
    """After a change that did not commit: make the permissions say what the row says.

    Call it once the failed transaction is rolled back. The row is read again
    and locked here, not remembered from before the failure: another role
    change may have gone through in between, and that one stands. A member gets
    the role in their row; someone who is not a member of the organization
    loses ``granted``, the role the failed change had given them. Never raises:
    the caller is already reporting the failure that led here.
    """
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            # No RLS needed — users not RLS-protected
            cur.execute(
                "SELECT role FROM users WHERE id = %s AND org_id = %s FOR UPDATE",
                (user_id, org_id),
            )
            row = cur.fetchone()
            if row and row[0]:
                assign_role_to_user(user_id, row[0], org_id)
            elif not row and granted:
                remove_role_from_user(user_id, granted, org_id)
            conn.commit()
    except Exception:
        logger.exception("[MemberRoles] could not restore permissions after a failed change")
