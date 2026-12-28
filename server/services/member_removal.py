"""Removing a member from an organization.

One function for every caller that removes a member (the members screen, SCIM),
so what a removal closes cannot differ between them.
"""

import logging

from services.actions.ownership import reassign_actions_to_admin
from services.connectors.ownership import reassign_connectors_to_admin
from services.laptop import store as laptop_store
from services.member_handover import hand_over
from services.member_roles import is_admin, other_admins
from utils.auth.enforcer import get_user_roles_in_org, remove_role_from_user
from utils.auth.service_tokens import revoke_member_mcp_tokens
from utils.auth.stateless_auth import set_rls_context
from utils.auth.token_management import purge_mcp_user_credentials
from utils.db.connection_pool import db_pool
from utils.secrets.pending_deletions import drain_secret_deletions

logger = logging.getLogger(__name__)

NOT_FOUND = "not_found"
LAST_ADMIN = "last_admin"


class MemberRemovalRefused(Exception):
    """The member was not removed. ``code`` is NOT_FOUND or LAST_ADMIN."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def remove_org_member(org_id: str, target_user_id: str, before=None) -> str:
    """Delete a member's account and everything that lets them back in. Returns their email.

    Their actions, connectors, servers and the organization's report
    addresses pass to an admin, their laptops and MCP tokens are revoked, and
    their chats and incidents stay in the org. Raises ``MemberRemovalRefused``
    when the user is not in this org, or is its last admin. The caller records
    the audit event: it knows who asked.

    ``before(cursor)`` runs first in the removal's transaction. What it locks
    stays locked until the account is gone, and what it raises stops the
    removal.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        # First, because it commits: everything from the lock below to the
        # delete has to be one transaction, or the lock is gone before the
        # delete it protects. Pins the org the caller already checked, not a
        # cached users.org_id.
        rls_org = set_rls_context(
            cursor, conn, target_user_id, org_id=org_id, log_prefix="[OrgRemoveMember]"
        )
        if before:
            before(cursor)
        # Locks the org's admins: two removals at once (an IdP sends them in
        # parallel) would each count the other's target and leave no admin.
        remaining_admins = other_admins(cursor, org_id, target_user_id)
        # Locked: someone accepting another organization's invitation right
        # now either has moved already, and is not found here, or waits. Read
        # unlocked, their things here would be handed over and the delete
        # below would then find nobody.
        cursor.execute(
            "SELECT role, email FROM users WHERE id = %s AND org_id = %s FOR UPDATE",
            (target_user_id, org_id),
        )
        target_row = cursor.fetchone()
        # Not in this org — don't delete another org's onboarding row
        if not target_row:
            raise MemberRemovalRefused(NOT_FOUND)
        if remaining_admins < 1 and is_admin(target_row[0], target_user_id, org_id):
            raise MemberRemovalRefused(LAST_ADMIN)

        # Clear FK references before deleting the user.
        # No ON DELETE CASCADE, so a leftover onboarding row blocks the delete:
        # also one kept by an organization they onboarded and have since left.
        cursor.execute(
            "DELETE FROM onboarding_selections WHERE user_id = %s", (target_user_id,)
        )
        cursor.execute(
            "DELETE FROM org_invitations WHERE invited_by = %s", (target_user_id,)
        )
        # An invitation still waiting for their own address would let them
        # register again and walk back in with its role.
        cursor.execute(
            """UPDATE org_invitations SET status = 'expired'
               WHERE org_id = %s AND LOWER(email) = LOWER(%s) AND status = 'pending'""",
            (org_id, target_row[1]),
        )
        cursor.execute(
            "UPDATE organizations SET created_by = NULL WHERE created_by = %s", (target_user_id,)
        )
        # Clean up user-scoped data (RLS-protected tables).
        # Reassign while the user row still exists so RLS can see the org.
        if rls_org:
            reassign_actions_to_admin(cursor, rls_org, target_user_id)
            reassign_connectors_to_admin(cursor, rls_org, target_user_id)
            # Their laptops are their own logins: they do not pass to an admin.
            laptop_store.revoke_user_installs(cursor, rls_org, target_user_id)
        # A token acts as its owner. Leaving it active would keep the
        # removed member's access to the org alive from outside.
        revoke_member_mcp_tokens(cursor, target_user_id, org_id)
        # Their own Entra links go with them. The secrets are queued in this
        # transaction and deleted after it commits, or retried later.
        mcp_links = purge_mcp_user_credentials(cursor, org_id, user_id=target_user_id)
        hand_over(cursor, org_id, target_user_id, target_row[1])
        # Their own phone number.
        for tbl in ("rca_notification_phones",):
            cursor.execute(f"DELETE FROM {tbl} WHERE user_id = %s", (target_user_id,))

        cursor.execute(
            "DELETE FROM users WHERE id = %s AND org_id = %s RETURNING id",
            (target_user_id, org_id),
        )
        if not cursor.fetchone():
            conn.rollback()
            raise MemberRemovalRefused(NOT_FOUND)
        conn.commit()

    # The account is gone and that is committed: a failure from here on must
    # not report the removal as failed (a retry would find nobody, and nothing
    # would be audited). A role left behind names an account that no longer
    # exists, and admins are counted from the accounts that do.
    try:
        for role in get_user_roles_in_org(target_user_id, org_id):
            remove_role_from_user(target_user_id, role, org_id)
    except Exception:
        logger.exception("Removed a member but could not remove their roles")
    # Never raises: a secret it cannot delete stays queued for the retry task.
    drain_secret_deletions([ref for _, _, ref in mcp_links])
    return target_row[1]
