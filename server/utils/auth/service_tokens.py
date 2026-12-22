"""Lookup identifiers and expiry for high-entropy, user-issued service bearers."""
from datetime import datetime, timedelta, timezone
import hashlib

def token_digest(bearer: str) -> str:
    return "sha256:" + hashlib.sha256(bearer.encode("utf-8")).hexdigest()


def token_expiry(days):
    """When a new token stops working. None when no lifetime was asked for: it does not expire."""
    if days is None:
        return None
    if isinstance(days, str) and days.isascii() and days.isdigit() and len(days) <= 6:
        days = int(days)
    if type(days) is not int or days < 1:
        raise ValueError("expires_days must be a positive integer")
    try:
        return datetime.now(timezone.utc) + timedelta(days=days)
    except OverflowError:
        raise ValueError("expires_days is too large") from None


# What an MCP token (alias t) can do now: 'active', 'expired', 'revoked', or
# 'paused'. The MCP server accepts only 'active' and the token list shows the
# rest, so the two cannot disagree. Paused: an admin holds the secret of a
# member's token (issued_by), and that admin is no longer an admin here, or the
# member now is one. Rotating it gives a secret that works again.
MCP_TOKEN_STATE_SQL = """CASE
    WHEN t.status <> 'active' THEN t.status
    WHEN t.expires_at IS NOT NULL AND t.expires_at <= NOW() THEN 'expired'
    WHEN t.issued_by IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM users a JOIN users o ON o.org_id = a.org_id
        WHERE a.id = t.issued_by AND a.org_id = t.org_id AND a.role = 'admin'
          AND o.id = t.user_id AND o.role IS DISTINCT FROM 'admin') THEN 'paused'
    ELSE 'active' END"""


def revoke_member_mcp_tokens(cursor, user_id, org_id):
    """Revoke the tokens a member holds in an org they are leaving.

    Tokens stay in the org they were made in (org_backfill does not move them),
    so their history stays too. Revoked, they do not come back if the member does.
    """
    cursor.execute(
        "UPDATE mcp_tokens SET status = 'revoked' "
        "WHERE user_id = %s AND org_id = %s AND status = 'active'",
        (user_id, org_id),
    )


def migrate_tokens(cur):
    """Convert the join keys atomically while services are stopped. Lifetimes are left as they are."""
    cur.execute("SELECT pg_advisory_xact_lock(73509248)")
    cur.execute("SELECT 1 FROM pg_constraint WHERE conrelid = 'mcp_tokens'::regclass "
                "AND conname = 'mcp_tokens_digest_only'")
    if cur.fetchone():
        return
    cur.execute("SET LOCAL myapp.mcp_token_resolve = 'true'")
    cur.execute("SET LOCAL myapp.kubectl_token_resolve = 'true'")
    cur.execute("LOCK TABLE mcp_tokens, kubectl_agent_tokens, active_kubectl_connections IN ACCESS EXCLUSIVE MODE")
    for table in ("mcp_tokens", "kubectl_agent_tokens", "active_kubectl_connections"):
        cur.execute(f"UPDATE {table} SET token = 'sha256:' || encode(sha256(convert_to(token, 'UTF8')), 'hex') "
                    "WHERE token !~ '^sha256:[0-9a-f]{64}$'")
        cur.execute(f"ALTER TABLE {table} ADD CONSTRAINT {table}_digest_only "
                    "CHECK (token ~ '^sha256:[0-9a-f]{64}$')")
