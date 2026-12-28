"""What a removed member set up for the organization passes to an admin.

Their connectors and actions already do (``services/connectors/ownership.py``,
``services/actions/ownership.py``). This covers the rest that is recorded under
one member but used by everyone: the servers they added, the
addresses the organization's reports go to, the settings and documents they
were the last to save, the repositories they connected, and the alert webhooks
whose address carries their user id.
"""

import logging

from utils.auth import ROLE_ADMIN

logger = logging.getLogger(__name__)

# The admin ``reassign_connectors_to_admin`` moves the credentials to.
_HEIR_SQL = """
    SELECT id FROM users
    WHERE org_id = %s AND role = %s AND id <> %s
    ORDER BY created_at
    LIMIT 1
"""

# (table, the columns that make a row the same thing as one the admin has)
_HANDED_OVER = (
    ("user_manual_vms", ("ip_address", "port")),
    ("rca_notification_emails", ("email",)),
    # One row per organization and setting, under whoever saved it last
    # (``store_user_preference``): the organization's settings, not the person's.
    ("user_preferences", ("org_id", "preference_key")),
)

# Read by the whole organization, so they outlive a member nobody takes them
# from. A member who joins another organization has their rows moved or deleted,
# though, and these are not theirs. (table, which of its rows)
_ORG_READ = (
    # Also under whoever saved last. One written for an incident goes where the incident goes.
    ("artifacts", "AND mine.incident_id IS NULL"),
    ("artifact_versions", "AND mine.artifact_id IN (SELECT id FROM artifacts WHERE incident_id IS NULL)"),
)

# What a removed member connected for the organization: without the link no
# pull request is reviewed and no repository synced, and a repository left under
# them is listed for nobody. On a move these go with the member, like any
# connector that is not the organization's own (``_ORG_OWNED_PROVIDERS``).
# (table, what makes two rows the same, which of its rows)
_CONNECTED = (
    # A link they had disconnected says what they may link again: not the admin's to inherit.
    ("user_github_installations", ("installation_id",), "AND mine.disconnected_at IS NULL"),
    # The two providers whose connection passes to the admin as well.
    ("connected_repos", ("provider", "repo_full_name"), "AND mine.provider IN ('github', 'gitlab')"),
)


def _move(cursor, table: str, same: tuple, org_id: str, user_id: str, heir: str, which: str = "") -> None:
    """Give ``heir`` the rows of ``table`` they do not already have one like."""
    already_theirs = " AND ".join(f"other.{column} IS NOT DISTINCT FROM mine.{column}" for column in same)
    cursor.execute(
        f"""UPDATE {table} mine SET user_id = %s
             WHERE mine.user_id = %s AND mine.org_id = %s {which}
               AND NOT EXISTS (SELECT 1 FROM {table} other
                                WHERE other.user_id = %s AND {already_theirs})""",
        (heir, user_id, org_id, heir),
    )


def _pass_rows(cursor, org_id: str, user_id: str, heir: str, email: str | None) -> None:
    """Move what ``user_id`` holds for the organization to ``heir``. What is left stays for the caller to delete."""
    # Their own address is not the organization's: they stop getting reports,
    # also when the row is under an admin who took it over from someone else.
    cursor.execute(
        "DELETE FROM rca_notification_emails WHERE (user_id = %s OR org_id = %s) AND LOWER(email) = LOWER(%s)",
        (user_id, org_id, email or ""),
    )
    # An address the organization cannot vouch for (not a member's, not on a
    # domain it verified) may be the leaver's second one: it passes to the
    # admin switched off, for them to turn on if it is the team's.
    cursor.execute(
        """UPDATE rca_notification_emails mine SET is_enabled = FALSE
            WHERE mine.user_id = %s AND mine.org_id = %s
              AND NOT EXISTS (SELECT 1 FROM users member
                               WHERE member.org_id = %s AND member.id <> %s
                                 AND LOWER(member.email) = LOWER(mine.email))
              AND NOT EXISTS (SELECT 1 FROM org_sso_domains verified
                               WHERE verified.org_id = %s AND verified.verified_at IS NOT NULL
                                 AND LOWER(verified.domain) = LOWER(split_part(mine.email, '@', 2)))""",
        (user_id, org_id, org_id, user_id, org_id),
    )
    for table, same in _HANDED_OVER:
        _move(cursor, table, same, org_id, user_id, heir)
    for table, which in _ORG_READ:
        cursor.execute(
            f"UPDATE {table} mine SET user_id = %s WHERE mine.user_id = %s AND mine.org_id = %s {which}",
            (heir, user_id, org_id),
        )


def _heir(cursor, org_id: str, user_id: str) -> str | None:
    cursor.execute(_HEIR_SQL, (org_id, ROLE_ADMIN, user_id))
    row = cursor.fetchone()
    return row[0] if row else None


def hand_over(cursor, org_id: str, user_id: str, email: str | None) -> None:
    """Run in the removal's transaction, before the user row is deleted.

    With no other admin to take them, the rows are deleted, as before.
    """
    heir = _heir(cursor, org_id, user_id)
    if heir:
        _pass_rows(cursor, org_id, user_id, heir, email)
        _pass_connected(cursor, org_id, user_id, heir)
    for table, _ in _HANDED_OVER:
        cursor.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))

    if heir:
        # Addresses already pointing at this member follow, before the row
        # they point at is deleted and takes them with it.
        pass_on_webhook_addresses(cursor, org_id, user_id, heir)
        cursor.execute(
            """INSERT INTO removed_member_heirs (user_id, org_id, heir_user_id) VALUES (%s, %s, %s)
               ON CONFLICT (user_id) DO UPDATE SET heir_user_id = EXCLUDED.heir_user_id""",
            (user_id, org_id, heir),
        )


def _pass_connected(cursor, org_id: str, user_id: str, heir: str) -> None:
    from routes.github.github_app import hand_off_import_state

    # Where the admin has their own link, it takes on what this one knew of the import.
    hand_off_import_state(cursor, user_id)
    # A link the admin once disconnected is not one they have: left in place it
    # would count as theirs below, and the organization's only live link would
    # be deleted with the member.
    cursor.execute(
        """DELETE FROM user_github_installations old
            WHERE old.user_id = %s AND old.disconnected_at IS NOT NULL
              AND old.installation_id IN (SELECT mine.installation_id FROM user_github_installations mine
                                           WHERE mine.user_id = %s AND mine.org_id = %s
                                             AND mine.disconnected_at IS NULL)""",
        (heir, user_id, org_id),
    )
    for table, same, which in _CONNECTED:
        _move(cursor, table, same, org_id, user_id, heir, which)
        # What is left the admin already has: a second copy would be synced twice.
        cursor.execute(f"DELETE FROM {table} mine WHERE mine.user_id = %s AND mine.org_id = %s {which}", (user_id, org_id))


def keep_in_org(cursor, org_id: str, user_id: str) -> None:
    """For a member who is joining another organization: what a removal hands to an admin stays here too.

    Their servers with the SSH keys those connect with, the report addresses,
    the settings and the documents. Some may be a removed member's that this one had taken
    over. With no admin left they stay with the leaver, for the caller to move
    or delete.
    """
    heir = _heir(cursor, org_id, user_id)
    if not heir:
        return
    cursor.execute("SELECT email FROM users WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    _pass_rows(cursor, org_id, user_id, heir, row[0] if row else None)
    # Or the servers would show as ready and fail to connect.
    cursor.execute(
        """UPDATE user_tokens SET user_id = %s
            WHERE user_id = %s AND org_id = %s
              AND id IN (SELECT ssh_key_id FROM user_manual_vms WHERE user_id = %s AND org_id = %s)""",
        (heir, user_id, org_id, heir, org_id),
    )


def pass_on_webhook_addresses(cursor, org_id: str, user_id: str, heir: str) -> None:
    """The addresses this organization pointed at a member now point at ``heir``.

    For a member who is leaving it, by removal or by joining another
    organization. Only this organization's rows: nothing of it may follow
    someone into the next one.
    """
    cursor.execute(
        "UPDATE removed_member_heirs SET heir_user_id = %s WHERE heir_user_id = %s AND org_id = %s",
        (heir, user_id, org_id),
    )


def webhook_owner(user_id: str) -> str:
    """Whose alerts a webhook address delivers: the admin who took over, for a removed member's.

    The address was pasted into Datadog, Grafana or PagerDuty by someone who
    may since have left, and nobody would know to change it there. Any other
    id, and any failure, comes back unchanged for the route to judge. So does
    the id of a removed member whose heir is no longer in the organization the
    address belongs to: the alerts are that organization's, and must not be
    filed in the one the heir went to.
    """
    if not isinstance(user_id, str) or not user_id or len(user_id) > 255:
        return user_id
    try:
        from utils.db.connection_pool import db_pool

        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """SELECT heir.id FROM removed_member_heirs gone
                     JOIN users heir ON heir.id = gone.heir_user_id AND heir.org_id = gone.org_id
                    WHERE gone.user_id = %s""",
                (user_id,),
            )
            row = cursor.fetchone()
    except Exception as e:
        logger.warning("Could not look up who took over a webhook address: %s", type(e).__name__)
        return user_id
    return row[0] if row else user_id


def webhook_address_follows_owner(_endpoint, values) -> None:
    """Flask URL preprocessor: every ``…/webhook/<user_id>`` route gets the current owner's id."""
    from flask import request

    if values and "user_id" in values and "/webhook/" in request.path:
        values["user_id"] = webhook_owner(values["user_id"])
