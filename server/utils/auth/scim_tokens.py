"""The per-organization SCIM bearer token.

An organization has at most one. Only its digest is stored, and a row in
``org_scim_tokens`` is what "SCIM is on" means for that organization.
"""

from __future__ import annotations

import secrets

from utils.auth.service_tokens import token_digest

TOKEN_PREFIX = "aurora_scim_"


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
    cur.execute("DELETE FROM org_scim_tokens WHERE org_id = %s RETURNING 1", (org_id,))
    return cur.fetchone() is not None


def org_for_token(cur, bearer: str) -> str | None:
    """The organization a presented token belongs to, or None."""
    if not bearer.startswith(TOKEN_PREFIX):
        return None
    # The digest of a 256-bit random token is the lookup key: there is no
    # per-row secret left to compare, so no timing to hide.
    cur.execute(
        "SELECT org_id FROM org_scim_tokens WHERE token_digest = %s",
        (token_digest(bearer),),
    )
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
    return row[0]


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
