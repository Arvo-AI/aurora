"""Lookup identifiers and expiry for high-entropy, user-issued service bearers."""
from datetime import datetime, timedelta, timezone
import hashlib

MAX_TOKEN_DAYS = 90


def token_digest(bearer: str) -> str:
    return "sha256:" + hashlib.sha256(bearer.encode("utf-8")).hexdigest()


def token_expiry(days):
    if days is None:
        days = MAX_TOKEN_DAYS
    if isinstance(days, str) and days.isascii() and days.isdigit() and len(days) <= 3:
        days = int(days)
    if type(days) is not int or not 1 <= days <= MAX_TOKEN_DAYS:
        raise ValueError(f"expires_days must be an integer between 1 and {MAX_TOKEN_DAYS}")
    return datetime.now(timezone.utc) + timedelta(days=days)


def migrate_tokens(cur):
    """Convert the join keys and legacy unbounded lifetimes atomically while services are stopped."""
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
        if table != "active_kubectl_connections":
            cur.execute(f"UPDATE {table} SET expires_at = NOW() + INTERVAL '90 days' WHERE expires_at IS NULL")
            cur.execute(f"ALTER TABLE {table} ALTER COLUMN expires_at SET NOT NULL")
