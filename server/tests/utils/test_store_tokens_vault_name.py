"""Where store_tokens_in_db puts a secret in Vault, and when it replaces the one in use.

An org's credential row is one per (org, provider), and its secret is named the
same way. Naming it by the member who saved it let a member who moved to
another org overwrite the first org's secret by saving the same provider there.
Each save writes a new secret, which only takes effect once the row points at it.
"""

from contextlib import contextmanager

import pytest

import utils.auth.token_management as tm
import utils.secrets.secret_ref_utils as sru

ORG_NAME = sru.token_secret_name("anyone", "railway", "org-1")


def test_an_orgs_secret_is_named_by_org_and_provider_not_by_who_saved_it():
    assert sru.token_secret_name("admin-a", "railway", "org-1") == sru.token_secret_name("admin-b", "railway", "org-1")
    assert sru.token_secret_name("admin-b", "railway", "org-1") != sru.token_secret_name("admin-b", "railway", "org-2")
    assert sru.token_secret_name("admin-b", "railway", "org-1") != sru.token_secret_name("admin-b", "vercel", "org-1")


def test_a_row_without_an_org_never_takes_a_name_saved_before():
    """Rows saved before point at aurora-dev-{user}-{provider}-token; nothing may write there again."""
    legacy = "aurora-dev-admin-b-railway-token"

    assert sru.token_secret_name("admin-b", "railway", None) != legacy
    assert sru.token_secret_name("admin-b", "railway", "org-1") != legacy


@pytest.fixture
def store(monkeypatch):
    """store_tokens_in_db against a fake Vault and database; returns what happened."""
    written = {"names": [], "statements": [], "queued": [], "deleted": []}
    db = {"member_of": "org-1", "previous": None}

    class _Cursor:
        last = None

        def execute(self, sql, params=None):
            written["statements"].append(sql)
            self.last = sql

        def fetchone(self):
            if "FROM users" in self.last:
                return (db["member_of"], None)
            if "FROM user_tokens" in self.last and db["previous"]:
                return (db["previous"], None)
            return None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            written["committed"] = True

        def rollback(self):
            pass

    @contextmanager
    def _admin_connection():
        yield _Conn()

    class _Secrets:
        def store_secret(self, name, value):
            written["names"].append(name)
            return f"vault:kv/data/aurora/users/{name}"

    def _queue(cursor, refs):
        refs = [r for r in refs if r]
        written["queued"].extend(refs)
        return refs

    monkeypatch.setattr(tm.db_pool, "get_admin_connection", _admin_connection)
    monkeypatch.setattr("utils.secrets.secret_ref_utils.SecretRefManager", _Secrets)
    monkeypatch.setattr("utils.secrets.secret_cache.clear_secret_cache", lambda ref: None)
    monkeypatch.setattr("utils.secrets.pending_deletions.queue_secret_deletions", _queue)
    monkeypatch.setattr("utils.secrets.pending_deletions.drain_secret_deletions",
                        lambda refs: written["deleted"].extend(refs))
    monkeypatch.setattr(tm, "_schedule_prediscovery", lambda user_id: None)

    def _run(rls_org="org-1", member_of="org-1", previous=None, **kwargs):
        db.update(member_of=member_of, previous=previous)
        monkeypatch.setattr(tm, "set_rls_context", lambda *a, **k: rls_org)
        tm.store_tokens_in_db("admin-b", {"webhook_secret": "s"}, "railway",
                              schedule_prediscovery=False, org_id="org-1", **kwargs)
        return written

    _run.written = written
    return _run


def test_each_save_writes_a_new_secret_under_the_orgs_name(store):
    store()
    written = store()

    first, second = written["names"]
    assert first.startswith(ORG_NAME + "-")
    assert second.startswith(ORG_NAME + "-")
    assert first != second
    assert written.get("committed")


def test_the_secret_a_save_replaces_is_deleted_once_the_row_points_elsewhere(store):
    previous = f"vault:kv/data/aurora/users/{ORG_NAME}"

    written = store(previous=previous)

    assert written["queued"] == [previous]
    assert written["deleted"] == [previous]


def test_a_secret_named_by_the_user_who_saved_it_is_never_deleted(store):
    """Saved before secrets were named by org; another org's row may point at it."""
    written = store(previous="vault:kv/data/aurora/users/aurora-dev-admin-b-railway-token")

    assert written["queued"] == []
    assert written["deleted"] == []


def test_a_user_no_longer_in_the_org_links_nothing_and_leaves_nothing_behind(store):
    with pytest.raises(PermissionError):
        store(member_of="org-2", previous=f"vault:kv/data/aurora/users/{ORG_NAME}")

    written = store.written
    assert not any("INSERT INTO user_tokens" in sql for sql in written["statements"])
    # Only the secret this save wrote goes; the one in use stays.
    assert written["deleted"] == [f"vault:kv/data/aurora/users/{written['names'][0]}"]


def test_membership_is_read_under_a_lock_before_the_row_is_written(store):
    """A move updates the user's row, so it cannot land between the check and the write."""
    statements = store()["statements"]

    lock = next(i for i, sql in enumerate(statements) if "FROM users" in sql and "FOR SHARE" in sql)
    upsert = next(i for i, sql in enumerate(statements) if "INSERT INTO user_tokens" in sql)
    assert lock < upsert


def test_a_member_who_moved_while_saving_links_nothing(store):
    """The secret was named for one org; the row would be written in another."""
    with pytest.raises(RuntimeError):
        store(rls_org="org-2")

    assert not any("INSERT INTO user_tokens" in sql for sql in store.written["statements"])
    assert store.written["deleted"] == [f"vault:kv/data/aurora/users/{store.written['names'][0]}"]


def test_a_save_keeps_the_rows_owner_unless_it_takes_ownership(store):
    def owner_changes(statements):
        return [sql for sql in statements if sql.startswith("UPDATE user_tokens SET user_id")]

    assert owner_changes(store()["statements"]) == []
    assert len(owner_changes(store(take_ownership=True)["statements"])) == 1


def test_a_missing_secret_disconnects_only_a_row_still_pointing_at_it(monkeypatch):
    """A reader holding a reference a save just replaced must not clear the new one."""
    seen = {}

    class _Cursor:
        def execute(self, sql, params=None):
            seen["sql"], seen["params"] = sql, params

        def close(self):
            pass

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(sru, "resolve_org", lambda user_id: "org-1")
    monkeypatch.setattr(sru, "org_read_predicate", lambda user_id, org_id: ("org_id = %s", ("org-1",)))
    monkeypatch.setattr(sru, "connect_to_db_as_admin", _Conn)
    monkeypatch.setattr(sru, "set_rls_context", lambda *a, **k: "org-1")

    sru.SecretRefManager()._clear_secret_ref("admin-b", "railway", "vault:kv/data/aurora/users/old")

    assert "secret_ref = %s" in seen["sql"]
    assert seen["params"][-1] == "vault:kv/data/aurora/users/old"
