"""Sharing a chat by link: the owner or a chat auditor (admin) turns it on or
off; turning it off deletes the link. A new chat starts with a link unless the
org turned that off. The link opens a redacted transcript for members of the
chat's org, and for anyone only when the org allows public links."""

from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from flask import Flask

TOKEN = "t" * 43


class FakeCursor:
    def __init__(self, row):
        self.row, self.executed = row, []

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.row


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    import routes.chat_routes as chat_routes

    state = {"public": False, "reader_org": "org-1", "audits": [], "auditors": set()}
    monkeypatch.setattr(chat_routes, "set_rls_context", lambda *a, **k: None)
    monkeypatch.setattr(chat_routes, "get_org_id_from_request", lambda: state["reader_org"])
    monkeypatch.setattr(chat_routes, "org_allows_public_links", lambda org, cur=None: state["public"])
    monkeypatch.setattr(chat_routes, "may_audit_chats", lambda user, org: user in state["auditors"])
    monkeypatch.setattr(chat_routes, "record_audit_event", lambda *a, **k: state["audits"].append(a[2]))
    monkeypatch.setattr("utils.auth.stateless_auth._set_org_rls", lambda cur, org: None)
    monkeypatch.setattr("services.monitor.chat_audit.get_transcript", lambda cur, org, sid: {
        "chat": {"title": "Checkout 502s"}, "messages": [{"id": 0, "sender": "user", "text": "hi"}]})

    def call(name, args, row, method="GET", json=None, headers=None):
        cursor = FakeCursor(row)

        @contextmanager
        def admin_connection():
            @contextmanager
            def cur():
                yield cursor
            conn = MagicMock()
            conn.cursor = cur
            yield conn

        pool = MagicMock()
        pool.get_admin_connection = admin_connection
        monkeypatch.setattr(chat_routes, "db_pool", pool)
        handler = getattr(chat_routes, name)
        while hasattr(handler, "__wrapped__"):
            handler = handler.__wrapped__
        with Flask(__name__).test_request_context("/x", method=method, json=json, headers=headers or {}):
            response, status = handler(*args)
        return response.get_json(), status, cursor

    state["call"] = call
    return state


def share_row(token=None):
    # owner, share_token
    return ("owner", token)


def test_the_owner_turns_the_link_on_and_off(env):
    body, status, cur = env["call"]("set_chat_share", ("owner", "sess-1"), share_row(), "PUT", {"shared": True})
    assert status == 200 and body["path"].startswith("/share/org-1/") and len(body["path"]) >= 13 + 32
    # The row is locked before deciding, so two enables can't mint two tokens.
    assert cur.executed[0][0].rstrip().endswith("FOR UPDATE")
    body, status, cur = env["call"]("set_chat_share", ("owner", "sess-1"), share_row(TOKEN), "PUT", {"shared": False})
    assert status == 200 and body["path"] is None
    assert cur.executed[-1][1][0] is None  # turning it off deletes the link

    assert env["audits"] == ["share_chat", "unshare_chat"]


def test_a_failed_public_links_read_does_not_block_turning_a_link_off(env, monkeypatch):
    import routes.chat_routes as chat_routes

    def fail(org, cur=None):
        raise RuntimeError("read failed")
    monkeypatch.setattr(chat_routes, "org_allows_public_links", fail)
    _, status, cur = env["call"]("set_chat_share", ("owner", "sess-1"), share_row(TOKEN), "PUT", {"shared": False})
    # The link is already deleted when the read fails; the reply is 500 so the
    # button re-reads rather than mislabel it.
    assert status == 500 and any(sql.startswith("UPDATE") for sql, _ in cur.executed)
    assert env["audits"] == ["unshare_chat"]

def test_an_admin_shares_someone_elses_chat(env):
    env["auditors"] = {"admin"}
    body, status, cur = env["call"]("set_chat_share", ("admin", "sess-1"), share_row(), "PUT", {"shared": True})
    assert status == 200 and body["path"].startswith("/share/org-1/")
    # Written by the chat's id, not the caller's: the row isn't the admin's.
    assert not any("user_id = %s" in sql for sql, _ in cur.executed)


def test_someone_who_is_neither_owner_nor_auditor_gets_404(env):
    # Including someone who can see the chat through its incident or action.
    _, status, cur = env["call"]("set_chat_share", ("other", "sess-1"), share_row(), "PUT", {"shared": True})
    assert status == 404 and not any(sql.startswith("UPDATE") for sql, _ in cur.executed)
    _, status, _ = env["call"]("share_chat", ("other", "sess-1"), share_row(TOKEN))
    assert status == 404


def test_a_missing_chat_is_404(env):
    _, status, _ = env["call"]("share_chat", ("owner", "sess-1"), None)
    assert status == 404


def test_reading_the_link_changes_nothing(env):
    body, status, cur = env["call"]("share_chat", ("owner", "sess-1"), share_row())
    assert status == 200 and body["path"] is None
    assert not any(sql.startswith("UPDATE") for sql, _ in cur.executed)
    body, _, _ = env["call"]("share_chat", ("owner", "sess-1"), share_row(TOKEN))
    assert body["path"] == f"/share/org-1/{TOKEN}" and env["audits"] == []


def test_a_new_chat_gets_a_link_only_when_the_org_shares_by_default(monkeypatch):
    from utils.auth import viewer_run

    monkeypatch.setattr(viewer_run, "org_shares_by_default", lambda org, cur=None: True)
    token = viewer_run.new_chat_share_token("org-1")
    assert token and len(token) >= 32 and token != viewer_run.new_chat_share_token("org-1")
    monkeypatch.setattr(viewer_run, "org_shares_by_default", lambda org, cur=None: False)
    assert viewer_run.new_chat_share_token("org-1") is None
    assert viewer_run.new_chat_share_token(None) is None


class PrefCursor:
    """A cursor holding the org's preference row, or failing the read."""

    def __init__(self, value=None, fail=False):
        self.value, self.fail, self.executed = value, fail, []

    def execute(self, sql, params=None):
        self.executed.append(" ".join(sql.split()))
        if self.fail and "user_preferences" in sql:
            raise RuntimeError("read failed")

    def fetchone(self):
        return (self.value,) if self.value is not None else None


@pytest.mark.parametrize("value,on", [(None, True), ("true", True), ("false", False)])
def test_the_share_default_is_read_on_the_creating_connection(value, on):
    from utils.auth.viewer_run import org_shares_by_default

    cur = PrefCursor(value)
    assert org_shares_by_default("org-1", cur) is on
    assert cur.executed[0] == "SAVEPOINT share_default" and cur.executed[-1] == "RELEASE SAVEPOINT share_default"


def test_a_failed_share_default_read_makes_no_link_and_keeps_the_transaction():
    from utils.auth.viewer_run import new_chat_share_token

    cur = PrefCursor(fail=True)
    assert new_chat_share_token("org-1", cur) is None
    # Rolled back to the savepoint, so the chat's insert can still run.
    assert cur.executed[-1] == "ROLLBACK TO SAVEPOINT share_default"


@pytest.mark.parametrize("payload", [{"shared": "yes"}, ["invalid"], None])
def test_bad_body_is_400(env, payload):
    _, status, _ = env["call"]("set_chat_share", ("owner", "sess-1"), share_row(), "PUT", payload)
    assert status == 400


SIGNED_IN = {"X-User-ID": "reader"}


ROW = ("sess-1",)


def test_a_member_of_the_org_reads_the_transcript(env):
    body, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW, headers=SIGNED_IN)
    assert status == 200 and body == {"title": "Checkout 502s", "messages": [{"id": 0, "sender": "user", "text": "hi"}], "truncated": False}


def test_signed_out_must_sign_in_unless_the_org_allows_public_links(env):
    env["reader_org"] = None
    body, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW)
    assert status == 401 and body["code"] == "sign_in" and "messages" not in body
    env["public"] = True
    _, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW)
    assert status == 200


def test_another_orgs_member_is_told_it_belongs_elsewhere_unless_public(env):
    env["reader_org"] = "org-2"
    body, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW, headers=SIGNED_IN)
    assert status == 403 and body["code"] == "other_org" and "messages" not in body


def test_an_unknown_link_is_404(env):
    env["reader_org"] = None
    body, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), None)
    assert status == 404 and "code" not in body


@pytest.mark.parametrize("org,token,row", [("org-1", "short", ROW), ("org 1", TOKEN, ROW),
                                           ("org-1", TOKEN, None)])
def test_bad_or_unknown_links_are_404(env, org, token, row):
    _, status, _ = env["call"]("read_shared_chat", (org, token), row, headers=SIGNED_IN)
    assert status == 404


def test_another_orgs_member_reads_it_when_the_org_allows_public_links(env):
    env["reader_org"], env["public"] = "org-2", True
    _, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW, headers=SIGNED_IN)
    assert status == 200


def test_signed_in_without_an_org_is_not_told_to_sign_in(env):
    env["reader_org"] = None
    body, status, _ = env["call"]("read_shared_chat", ("org-1", TOKEN), ROW, headers=SIGNED_IN)
    assert status == 403 and body["code"] == "other_org"


def test_turning_a_link_on_or_off_needs_chat_write():
    from routes import chat_routes
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(chat_routes.chat_bp)
    rules = {r.endpoint.split(".")[-1]: r.methods for r in app.url_map.iter_rules() if r.rule.endswith("/share")}
    assert "PUT" in rules["set_chat_share"] and "PUT" not in rules["share_chat"]
