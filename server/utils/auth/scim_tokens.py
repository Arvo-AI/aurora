"""The per-organization SCIM bearer token.

An organization has at most one. Only its digest is stored, and a row in
``org_scim_tokens`` is what "SCIM is on" means for that organization.
"""

from __future__ import annotations

import secrets

from utils.auth.service_tokens import token_digest

TOKEN_PREFIX = "aurora_scim_"
# What an identity provider called a member. It means something to that
# provider only, so it is dropped when the provider or the organization changes.
FORGET_NAMES = "scim_user_name = NULL, scim_external_id = NULL, scim_email_sent = NULL"


def issue_token(cur, org_id: str, created_by: str) -> str:
    """Create the org's token, replacing any earlier one. Returns it once."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    cur.execute(
        """INSERT INTO org_scim_tokens (org_id, token_digest, created_by)
           VALUES (%s, %s, %s)
           ON CONFLICT (org_id) DO UPDATE SET
                token_digest = EXCLUDED.token_digest,
                created_by = EXCLUDED.created_by,
                created_at = NOW(),
                last_used_at = NULL""",
        (org_id, token_digest(token), created_by),
    )
    return token


def revoke_token(cur, org_id: str) -> bool:
    """Turn SCIM off. Also forgets what the IdP called each member.

    Another IdP connected later may use other names for the same people, and
    a stored name that no longer matches would keep it from finding them.
    Members are found again by their email.
    """
    cur.execute("DELETE FROM org_scim_tokens WHERE org_id = %s RETURNING 1", (org_id,))
    revoked = cur.fetchone() is not None
    # Every member, not only those with a name stored: one found by their
    # email may carry nothing but the mark that the provider sent an email.
    cur.execute(f"UPDATE users SET {FORGET_NAMES} WHERE org_id = %s", (org_id,))
    return revoked


def hold_token(cur, org_id: str, digest: str) -> bool:
    """Whether this is still the org's token, locked so that it stays so until the caller's transaction ends.

    The digest is the one the request presented: a request can be held open
    after it was authenticated, and replacing the token in the meantime leaves
    a row for the organization that the old token must not pass on.

    A key-share lock: turning SCIM off and replacing the token wait for it,
    and the "last used" stamp of other requests does not. With a plain share
    lock every request arriving after a quiet minute waited, holding a
    connection, for the creations in progress to finish.
    """
    cur.execute(
        "SELECT 1 FROM org_scim_tokens WHERE org_id = %s AND token_digest = %s FOR KEY SHARE",
        (org_id, digest),
    )
    return cur.fetchone() is not None


def org_for_token(cur, bearer: str) -> tuple[str, str] | None:
    """``(org_id, digest)`` for a presented token, or None."""
    if not bearer.startswith(TOKEN_PREFIX):
        return None
    # The digest of a 256-bit random token is the lookup key: there is no
    # per-row secret left to compare, so no timing to hide.
    digest = token_digest(bearer)
    cur.execute("SELECT org_id FROM org_scim_tokens WHERE token_digest = %s", (digest,))
    row = cur.fetchone()
    if not row:
        return None
    # At most one write a minute, however often the IdP calls.
    cur.execute(
        """UPDATE org_scim_tokens SET last_used_at = NOW()
            WHERE org_id = %s
              AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '1 minute')""",
        (row[0],),
    )
    return row[0], digest


def scim_enabled(cur, org_id: str) -> bool:
    cur.execute("SELECT 1 FROM org_scim_tokens WHERE org_id = %s", (org_id,))
    return cur.fetchone() is not None


def token_status(cur, org_id: str) -> dict:
    cur.execute(
        "SELECT created_at, last_used_at FROM org_scim_tokens WHERE org_id = %s",
        (org_id,),
    )
    row = cur.fetchone()
    if not row:
        return {"enabled": False, "createdAt": None, "lastUsedAt": None}
    return {
        "enabled": True,
        "createdAt": row[0].isoformat() if row[0] else None,
        "lastUsedAt": row[1].isoformat() if row[1] else None,
    }
