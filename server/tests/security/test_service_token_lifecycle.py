"""Service credentials have a one-way lookup key. A lifetime is optional."""
from datetime import datetime, timedelta, timezone
import secrets
import pytest


def test_storage_keys_and_default_lifetime():
    from utils.auth.service_tokens import token_digest, token_expiry
    token = secrets.token_urlsafe(48)
    digest = token_digest(token)
    assert digest.startswith("sha256:") and len(digest) == 71
    assert token_digest(digest) != digest and token_digest(token) == digest
    now = datetime.now(timezone.utc)
    assert token_expiry(None) is None
    assert now + timedelta(days=29) < token_expiry(30) <= now + timedelta(days=30, seconds=2)
    assert now + timedelta(days=365) < token_expiry("366") <= now + timedelta(days=366, seconds=2)
    for days in (0, -1, False, 1.5, "", "x", 10**9):
        with pytest.raises(ValueError):
            token_expiry(days)


def test_legacy_credential_migration(db_session):
    from utils.auth.service_tokens import migrate_tokens, token_digest
    raw_mcp, raw_agent = (secrets.token_urlsafe(48) for _ in range(2))
    with db_session.cursor() as cur:
        for table in ("mcp_tokens", "kubectl_agent_tokens"):
            cur.execute(f"CREATE TEMP TABLE {table}(token VARCHAR(128) UNIQUE, expires_at TIMESTAMP)")
        cur.execute("CREATE TEMP TABLE active_kubectl_connections(token VARCHAR(128))")
        cur.execute("INSERT INTO mcp_tokens VALUES (%s, NULL)", (raw_mcp,))
        cur.execute("INSERT INTO kubectl_agent_tokens VALUES (%s, NOW() + INTERVAL '1 day')", (raw_agent,))
        cur.execute("INSERT INTO active_kubectl_connections VALUES (%s)", (raw_agent,))
        migrate_tokens(cur)
        migrate_tokens(cur)
        # A token that had no expiry before the upgrade still has none after it.
        cur.execute("SELECT token = %s, expires_at IS NULL FROM mcp_tokens", (token_digest(raw_mcp),))
        assert cur.fetchone() == (True, True)
        cur.execute("SELECT a.token = %s, a.expires_at BETWEEN NOW() AND NOW()+INTERVAL '2 days' FROM kubectl_agent_tokens a JOIN active_kubectl_connections c USING(token)", (token_digest(raw_agent),))
        assert cur.fetchone() == (True, True)
