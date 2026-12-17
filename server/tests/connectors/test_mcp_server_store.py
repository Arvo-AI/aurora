"""Every write to the org's MCP server list holds one lock, and never writes
over the real list after a failed read."""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from connectors.mcp_connector import store

USER, ORG = "u-1", "org-1"


def _server(label):
    return {"label": label, "url": f"https://{label}.example.test/mcp", "tools": [{"name": "t"}]}


@pytest.fixture
def org(monkeypatch):
    state = SimpleNamespace(
        servers=[_server("docs"), _server("wiki")], saved=[], locks=[], commits=0,
        read_error=None, deleted=(True, 1),
    )

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            if "pg_advisory_xact_lock" in sql:
                state.locks.append(params[0])

    class Conn:
        def cursor(self):
            return Cursor()

        def commit(self):
            state.commits += 1

    @contextmanager
    def connection():
        yield Conn()

    def read(_user, _provider, org_id=None, *, raise_on_error=False):
        if state.read_error:
            if raise_on_error:
                raise state.read_error
            return {}
        return {"servers": [dict(s) for s in state.servers]}

    def store_tokens(_user, blob, _provider, **_kw):
        state.saved.append([s["label"] for s in blob["servers"]])
        state.servers = blob["servers"]

    # By dotted path: other tests replace these modules in sys.modules, and the
    # store imports them at call time from there.
    monkeypatch.setattr("utils.auth.stateless_auth.resolve_org_id", lambda _u: ORG)
    monkeypatch.setattr(
        "utils.db.connection_pool.db_pool", SimpleNamespace(get_admin_connection=connection)
    )
    monkeypatch.setattr("utils.auth.token_management.get_token_data", read)
    monkeypatch.setattr("utils.auth.token_management.store_tokens_in_db", store_tokens)
    monkeypatch.setattr(
        "utils.secrets.secret_ref_utils.delete_user_secret", lambda *_a: state.deleted
    )
    return state


@pytest.mark.parametrize(
    "write",
    [
        lambda: store.upsert_server(USER, _server("new")),
        lambda: store.upsert_server(USER, _server("new"), create_only=True),
        lambda: store.remove_server(USER, "docs"),
        lambda: store.set_tool_mode(USER, "docs", "t", "confirm"),
        lambda: store.update_auth(USER, "docs", {"type": "bearer", "token": "x"}),
    ],
    ids=["upsert", "create", "remove", "tool_mode", "update_auth"],
)
def test_every_writer_holds_the_orgs_lock(org, write):
    write()

    assert org.locks == [f"mcp-servers:{ORG}"]
    assert len(org.saved) == 1
    assert org.commits == 1


def test_a_failed_read_never_saves_over_the_list(org):
    org.read_error = RuntimeError("vault sealed")

    with pytest.raises(RuntimeError):
        store.remove_server(USER, "docs")

    assert org.saved == []


def test_removing_the_last_server_raises_when_the_list_cannot_be_deleted(org):
    org.servers = [_server("docs")]
    org.deleted = (False, 0)

    with pytest.raises(RuntimeError):
        store.remove_server(USER, "docs")


def test_create_only_refuses_an_existing_label(org):
    assert store.upsert_server(USER, _server("docs"), create_only=True) == (
        False, "A server labelled 'docs' already exists", 409,
    )
    assert org.saved == []
    assert org.commits == 1


def test_a_write_that_changes_nothing_saves_nothing(org):
    assert store.remove_server(USER, "unknown") is False
    assert store.set_tool_mode(USER, "docs", "missing", "confirm")[0] is False

    assert org.saved == []


def test_an_upsert_replaces_a_server_with_the_same_label(org):
    replacement = {**_server("docs"), "url": "https://moved.example.test/mcp"}

    assert store.upsert_server(USER, replacement) == (True, "", 200)

    assert org.saved == [["docs", "wiki"]]
    assert org.servers[0]["url"] == "https://moved.example.test/mcp"


def test_a_new_server_past_the_cap_is_refused(org, monkeypatch):
    monkeypatch.setattr(store, "MAX_SERVERS", 2)

    assert store.upsert_server(USER, _server("new")) == (
        False, "At most 2 MCP servers can be registered", 400,
    )
    assert org.saved == []


def test_a_raised_cap_lets_a_new_server_in(org, monkeypatch):
    monkeypatch.setattr(store, "MAX_SERVERS", 3)

    assert store.upsert_server(USER, _server("new")) == (True, "", 200)
    assert org.saved == [["docs", "wiki", "new"]]


def test_replacing_a_server_at_the_cap_is_still_allowed(org, monkeypatch):
    monkeypatch.setattr(store, "MAX_SERVERS", 2)

    assert store.upsert_server(USER, _server("docs")) == (True, "", 200)


@pytest.mark.parametrize(
    "raw, expected",
    [(None, 10), ("", 10), ("25", 25), ("0", 1), ("-3", 1), ("many", 10)],
)
def test_the_cap_is_read_from_mcp_max_servers(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MCP_MAX_SERVERS", raising=False)
    else:
        monkeypatch.setenv("MCP_MAX_SERVERS", raw)
    try:
        assert importlib.reload(store).MAX_SERVERS == expected
    finally:
        monkeypatch.undo()
        importlib.reload(store)
