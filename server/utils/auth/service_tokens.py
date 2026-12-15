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
