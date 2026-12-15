"""Per-user MCP credentials and their secrets, against Postgres.

Skipped when Postgres is not reachable. The secrets backend is an in-memory
stand-in that can be made to fail, to show a secret whose row is gone is
always deleted eventually and never orphaned.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import utils.secrets as secrets_package
from utils.auth import token_management as tm
from utils.secrets import pending_deletions

ORG, OTHER_ORG = "org-1", "org-2"
ALICE, BOB = "u-alice", "u-bob"
URL = "https://mcp.example.test/mcp"


class _Secrets:
    def __init__(self):
        self.values, self.down = {}, False

    def store_secret(self, name, value):
        ref = f"vault:kv/data/aurora/users/{name}"
        self.values[ref] = value
        return ref

    def get_secret(self, ref):
        return self.values[ref]

    def delete_secret(self, ref):
        if self.down:
            raise RuntimeError("vault sealed")
        self.values.pop(ref, None)


@pytest.fixture
def db(db_session, monkeypatch):
    with db_session.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE users (id VARCHAR(255) PRIMARY KEY, email TEXT, org_id VARCHAR(255));
            CREATE TEMP TABLE mcp_user_credentials (
                id SERIAL PRIMARY KEY,
                org_id VARCHAR(255) NOT NULL,
                user_id VARCHAR(255) NOT NULL,
                label VARCHAR(64) NOT NULL,
                secret_ref VARCHAR(512) NOT NULL,
                server_url TEXT NOT NULL,
                client_id VARCHAR(255) NOT NULL,
                last_used_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT NOW(),
                status VARCHAR(16) NOT NULL DEFAULT 'linked',
                updated_at TIMESTAMP DEFAULT NOW(),
                link_id VARCHAR(64) NOT NULL DEFAULT md5(random()::text),
                UNIQUE (org_id, user_id, label)
            );
            CREATE TEMP TABLE pending_secret_deletions (
                secret_ref VARCHAR(512) PRIMARY KEY,
                queued_at TIMESTAMP DEFAULT NOW(),
                attempts INTEGER NOT NULL DEFAULT 0
            );
        """)
        cur.executemany(
            "INSERT INTO users (id, email, org_id) VALUES (%s, %s, %s)",
            [(ALICE, "alice@example.com", ORG), (BOB, "bob@example.com", ORG)],
        )
    db_session.commit()

    @contextmanager
    def connection():
        try:
            yield db_session
        finally:
            db_session.rollback()

    pool = SimpleNamespace(get_admin_connection=connection)
    monkeypatch.setattr(tm, "db_pool", pool)
    monkeypatch.setattr(pending_deletions, "db_pool", pool)
    monkeypatch.setattr(tm, "set_rls_context", lambda *_a, org_id=None, **_k: org_id)
    backend = _Secrets()
    monkeypatch.setattr(secrets_package, "get_secrets_backend", lambda: backend)
    monkeypatch.setattr(pending_deletions, "get_secrets_backend", lambda: backend)
    return SimpleNamespace(conn=db_session, secrets=backend)


def _link(user=ALICE, label="docs", refresh="refresh-1", org=ORG):
    return tm.store_mcp_user_credential(user, org, label, refresh, URL, "client")


def _queued(db):
    with db.conn.cursor() as cur:
        cur.execute("SELECT secret_ref FROM pending_secret_deletions ORDER BY secret_ref")
        return [row[0] for row in cur.fetchall()]


def test_a_new_sign_in_replaces_the_link_and_deletes_its_secret(db):
    first = _link(refresh="account-x")
    old_ref = tm.get_mcp_user_credential(ALICE, ORG, "docs").secret_ref

    second = _link(refresh="account-y")

    link = tm.get_mcp_user_credential(ALICE, ORG, "docs")
    assert second != first
    assert link.link_id == second
    assert db.secrets.values == {link.secret_ref: "account-y"}
    assert old_ref not in db.secrets.values
    assert _queued(db) == []


def test_a_refresh_is_kept_only_for_the_same_link(db):
    link_id = _link()

    assert tm.update_mcp_user_credential(ALICE, ORG, "docs", link_id, "refresh-2")
    link = tm.get_mcp_user_credential(ALICE, ORG, "docs")
    # The previous secret is deleted once the row points at the new one.
    assert db.secrets.values == {link.secret_ref: "refresh-2"}


class _FailingUpdate:
    """A connection whose writes of a refreshed secret reference fail."""

    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def cursor(self):
        real = self.conn.cursor()

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                real.close()

            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, sql, params=None):
                if sql.startswith("UPDATE mcp_user_credentials SET secret_ref"):
                    raise RuntimeError("database went away")
                return real.execute(sql, params)

        return Cursor()


def test_a_refresh_that_fails_to_save_keeps_the_links_current_secret(db, monkeypatch):
    link_id = _link(refresh="refresh-1")
    before = tm.get_mcp_user_credential(ALICE, ORG, "docs").secret_ref

    @contextmanager
    def failing():
        try:
            yield _FailingUpdate(db.conn)
        finally:
            db.conn.rollback()

    with monkeypatch.context() as patch:
        patch.setattr(tm, "db_pool", SimpleNamespace(get_admin_connection=failing))
        with pytest.raises(RuntimeError):
            tm.update_mcp_user_credential(ALICE, ORG, "docs", link_id, "refresh-2")

    link = tm.get_mcp_user_credential(ALICE, ORG, "docs")
    assert link.secret_ref == before
    assert db.secrets.values == {before: "refresh-1"}


def test_a_refresh_in_flight_cannot_restore_a_revoked_link(db):
    link_id = _link()
    assert tm.delete_mcp_user_credentials(ALICE, ORG, user_id=ALICE, label="docs") == 1

    assert not tm.update_mcp_user_credential(ALICE, ORG, "docs", link_id, "refresh-2")

    assert tm.get_mcp_user_credential(ALICE, ORG, "docs") is None
    assert db.secrets.values == {}


def test_a_refresh_in_flight_cannot_overwrite_a_newer_link(db):
    stale = _link(refresh="account-x")
    current = _link(refresh="account-y")

    assert not tm.update_mcp_user_credential(ALICE, ORG, "docs", stale, "account-x-rotated")

    link = tm.get_mcp_user_credential(ALICE, ORG, "docs")
    assert link.link_id == current
    assert db.secrets.values == {link.secret_ref: "account-y"}


def test_status_and_use_are_recorded_for_the_current_link_only(db):
    stale = _link()
    current = _link()

    tm.set_mcp_user_credential_status(ALICE, ORG, "docs", stale, "reconnect")
    tm.mark_mcp_user_credential_used(ALICE, ORG, "docs", stale)
    assert tm.get_mcp_user_credential(ALICE, ORG, "docs").status == "linked"
    assert tm.list_mcp_user_credentials(ALICE, ORG)[0]["lastUsedAt"] is None

    tm.mark_mcp_user_credential_used(ALICE, ORG, "docs", current)
    assert tm.list_mcp_user_credentials(ALICE, ORG)[0]["lastUsedAt"] is not None


def test_links_are_listed_per_org_with_the_members_email(db):
    _link(ALICE, "docs")
    _link(BOB, "wiki")
    _link(ALICE, "docs", org=OTHER_ORG)

    listed = tm.list_mcp_user_credentials(ALICE, ORG)

    assert [(row["displayName"], row["server"]) for row in listed] == [
        ("alice@example.com", "docs"), ("bob@example.com", "wiki"),
    ]
    assert all("user" not in row for row in listed)


def test_a_link_is_revoked_by_its_id_in_the_org_only(db):
    _link(BOB, "wiki")
    _link(BOB, "wiki", org=OTHER_ORG)
    link_id = tm.list_mcp_user_credentials(ALICE, ORG)[0]["id"]
    with db.conn.cursor() as cur:
        cur.execute("SELECT id FROM mcp_user_credentials WHERE org_id = %s", (OTHER_ORG,))
        other_id = cur.fetchone()[0]

    assert tm.delete_mcp_user_credential_by_id(ALICE, ORG, other_id) is None
    assert tm.delete_mcp_user_credential_by_id(ALICE, ORG, link_id) == (BOB, "wiki")

    assert tm.get_mcp_user_credential(BOB, ORG, "wiki") is None
    assert tm.get_mcp_user_credential(BOB, OTHER_ORG, "wiki") is not None
    assert len(db.secrets.values) == 1


def test_deleting_by_link_id_leaves_a_newer_sign_in(db):
    stale = _link(refresh="older")
    _link(refresh="newer")

    assert tm.delete_mcp_user_credentials(ALICE, ORG, user_id=ALICE, label="docs", link_id=stale) == 0

    link = tm.get_mcp_user_credential(ALICE, ORG, "docs")
    assert db.secrets.values == {link.secret_ref: "newer"}


def test_deleting_a_server_deletes_every_members_link_to_it_in_that_org(db):
    _link(ALICE, "docs")
    _link(BOB, "docs")
    _link(BOB, "wiki")
    _link(ALICE, "docs", org=OTHER_ORG)

    assert tm.delete_mcp_user_credentials(ALICE, ORG, label="docs") == 2

    assert tm.get_mcp_user_credential(BOB, ORG, "wiki") is not None
    assert tm.get_mcp_user_credential(ALICE, OTHER_ORG, "docs") is not None
    assert len(db.secrets.values) == 2


def test_a_secret_the_backend_cannot_delete_stays_queued_until_it_can(db):
    _link(ALICE, "docs")
    _link(ALICE, "wiki")
    db.secrets.down = True

    assert tm.delete_mcp_user_credentials(ALICE, ORG, user_id=ALICE) == 2

    assert tm.get_mcp_user_credential(ALICE, ORG, "docs") is None
    assert len(_queued(db)) == 2
    assert len(db.secrets.values) == 2

    db.secrets.down = False
    assert pending_deletions.drain_secret_deletions() == 0
    assert _queued(db) == []
    assert db.secrets.values == {}


def test_a_member_purge_queues_in_the_callers_transaction(db):
    _link(ALICE, "docs")
    _link(BOB, "docs")

    with db.conn.cursor() as cur:
        tm.purge_mcp_user_credentials(cur, ORG, user_id=ALICE)
        # Not committed: rolling back keeps both the link and its secret.
        db.conn.rollback()
    assert tm.get_mcp_user_credential(ALICE, ORG, "docs") is not None
    assert _queued(db) == []

    with db.conn.cursor() as cur:
        refs = tm.purge_mcp_user_credentials(cur, ORG, user_id=ALICE)
        db.conn.commit()
    assert _queued(db) == refs
    assert len(refs) == 1
    pending_deletions.drain_secret_deletions(refs)
    assert _queued(db) == []
    assert len(db.secrets.values) == 1


def test_a_reference_past_its_retries_stays_queued_but_is_not_retried(db, monkeypatch):
    ref = "vault:kv/data/aurora/users/x"
    monkeypatch.setattr(pending_deletions, "MAX_ATTEMPTS", 2)
    with db.conn.cursor() as cur:
        pending_deletions.queue_secret_deletions(cur, [ref])
    db.conn.commit()
    db.secrets.values[ref] = "still here"
    db.secrets.down = True

    assert pending_deletions.drain_secret_deletions() == 1
    assert pending_deletions.drain_secret_deletions() == 1
    # Past MAX_ATTEMPTS: the retry task no longer tries it, but keeps the record.
    assert pending_deletions.drain_secret_deletions() == 0
    assert _queued(db) == [ref]

    db.secrets.down = False
    assert pending_deletions.drain_secret_deletions([ref]) == 0
    assert _queued(db) == []
    assert db.secrets.values == {}
