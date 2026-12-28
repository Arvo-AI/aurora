"""Removing a member from an organization.

One function for every caller that removes a member (the members screen, SCIM),
so what a removal closes cannot differ between them.
"""

import logging

from services.actions.ownership import reassign_actions_to_admin
from services.connectors.ownership import reassign_connectors_to_admin
from services.laptop import store as laptop_store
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


def remove_org_member(org_id: str, target_user_id: str) -> None:
    """Delete a member's account and everything that lets them back in.

    Their actions and connectors pass to an admin, their laptops and MCP
    tokens are revoked, and their chats and incidents stay in the org. Raises
    ``MemberRemovalRefused`` when the user is not in this org, or is its last
    admin. The caller records the audit event: it knows who asked.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        # No RLS needed — first query is on users (not RLS-protected); set_rls_context called below
        cursor.execute(
            "SELECT COUNT(*) FROM users WHERE org_id = %s AND role = 'admin' AND id != %s",
            (org_id, target_user_id),
        )
        remaining_admins = cursor.fetchone()[0]
        cursor.execute(
            "SELECT role FROM users WHERE id = %s AND org_id = %s",
            (target_user_id, org_id),
        )
        target_row = cursor.fetchone()
        # Not in this org — don't delete another org's onboarding row
        if not target_row:
            raise MemberRemovalRefused(NOT_FOUND)
        if target_row[0] == "admin" and remaining_admins < 1:
            raise MemberRemovalRefused(LAST_ADMIN)

        # Clear FK references before deleting the user.
        # No ON DELETE CASCADE, so a leftover onboarding row blocks the delete.
        cursor.execute(
            "DELETE FROM onboarding_selections WHERE user_id = %s AND org_id = %s",
            (target_user_id, org_id),
        )
        cursor.execute(
            "DELETE FROM org_invitations WHERE invited_by = %s", (target_user_id,)
        )
        cursor.execute(
            "UPDATE organizations SET created_by = NULL WHERE created_by = %s", (target_user_id,)
        )
        # Clean up user-scoped data (RLS-protected tables).
        # Reassign while the user row still exists so RLS can see the org.
        # Pin the org the caller already checked, not a cached users.org_id.
        rls_org = set_rls_context(
            cursor, conn, target_user_id, org_id=org_id, log_prefix="[OrgRemoveMember]"
        )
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
        for tbl in (
            "user_manual_vms",
            "user_preferences", "rca_notification_emails", "rca_notification_phones",
        ):
            cursor.execute(f"DELETE FROM {tbl} WHERE user_id = %s", (target_user_id,))

        cursor.execute(
            "DELETE FROM users WHERE id = %s AND org_id = %s RETURNING id",
            (target_user_id, org_id),
        )
        row = cursor.fetchone()
        conn.commit()

    if not row:
        raise MemberRemovalRefused(NOT_FOUND)

    for role in get_user_roles_in_org(target_user_id, org_id):
        remove_role_from_user(target_user_id, role, org_id)
    # Never raises: a secret it cannot delete stays queued for the retry task.
    drain_secret_deletions([ref for _, _, ref in mcp_links])
