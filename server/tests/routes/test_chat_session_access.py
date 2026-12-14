"""Opening a chat by id: the owner, someone allowed to audit chats, the
incident's / action's readers, or any member when the owner shared the chat
with the org. Anyone else gets 403 with a message the chat page shows; an
unknown id is 404.
"""

from contextlib import contextmanager
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from flask import Flask

OWNER, OTHER = "uid-owner", "uid-other"


@pytest.fixture
def access(monkeypatch):
    """Who may do what: the audit rule and RBAC grants, set per test."""
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")  # config.rate_limiting needs one
    import routes.chat_routes as chat_routes

    state = {"auditor": False, "grants": {("incidents", "read"), ("actions", "read"), ("chat", "read")},
             "checked": [], "admin": False}

    def enforce(user_id, org_id, resource, action):
        state["checked"].append((resource, action))
        return (resource, action) in state["grants"]

    monkeypatch.setattr("utils.auth.viewer_run.may_audit_chats", lambda u, o: state["auditor"])
    monkeypatch.setattr(chat_routes, "may_audit_chats", lambda u, o: state["auditor"])
    monkeypatch.setattr("utils.auth.enforcer.enforce_with_reload", enforce)
    monkeypatch.setattr(
        "utils.auth.enforcer.get_user_roles_in_org",
        lambda u, o: ["admin"] if state["admin"] else ["viewer"],
    )
    monkeypatch.setattr(chat_routes, "set_rls_context", lambda *a, **k: None)
    monkeypatch.setattr(chat_routes, "get_org_id_from_request", lambda: "org-1")
    state["routes"] = chat_routes
    return state


def _cursor(row):
    cursor = MagicMock()
    cursor.fetchone.return_value = row
    cursor.fetchall.return_value = []
    return cursor


def _call(access, monkeypatch, name, row, caller, path="/x", json=None):
    chat_routes = access["routes"]
    cursor = _cursor(row)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    monkeypatch.setattr(chat_routes, "connect_to_db_as_user", lambda: conn)

    @contextmanager
    def admin_connection():
        @contextmanager
        def cur():
            yield cursor
        pooled = MagicMock()
        pooled.cursor = cur
        yield pooled

    pool = MagicMock()
    pool.get_admin_connection = admin_connection
    monkeypatch.setattr(chat_routes, "db_pool", pool)

    handler = getattr(chat_routes, name)
    while hasattr(handler, "__wrapped__"):  # strip the limiter and RBAC wrappers
        handler = handler.__wrapped__
    with Flask(__name__).test_request_context(path, json=json):
        if name == "get_chat_sessions":
            response, status = handler(caller)
        else:
            response, status = handler(caller, "sess-1")
    return response.get_json(), status, cursor


def _session_row(owner, *, incident_linked=False, action_run=False, org_shared=False, messages=None):
    now = datetime(2026, 1, 1)
    messages = messages if messages is not None else [{"sender": "user", "text": "hello"}]
    return ("sess-1", "Title", messages, now, now, {}, "active",
            owner, "inc-1" if incident_linked else None, {"card": 1}, owner, incident_linked, action_run,
            org_shared)


def _scope(kw):
    return (kw.get("incident_linked", False), kw.get("action_run", False), kw.get("org_shared", False))


ROUTES = {
    # route: the row its query returns for a chat owned by ``owner``
    "get_chat_session": _session_row,
    "get_chat_session_status": lambda owner, **kw: ("active", 1, owner, *_scope(kw)),
    "get_chat_messages": lambda owner, **kw: (kw.get("messages") or [{"sender": "user", "text": "hello"}],
                                              "active", owner, *_scope(kw)),
}


@pytest.mark.parametrize("name", ROUTES)
def test_the_owner_can_open_their_chat(access, monkeypatch, name):
    _, status, cursor = _call(access, monkeypatch, name, ROUTES[name](OWNER), OWNER)
    assert status == 200
    assert "AS incident_linked" in cursor.execute.call_args.args[0]
    assert "AS org_shared" in cursor.execute.call_args.args[0]


@pytest.mark.parametrize("name", ROUTES)
def test_another_member_gets_403_with_the_access_message(access, monkeypatch, name):
    from utils.auth.viewer_run import CHAT_ACCESS_DENIED

    body, status, _ = _call(access, monkeypatch, name, ROUTES[name](OWNER), OTHER)
    assert status == 403
    assert body == {"error": CHAT_ACCESS_DENIED, "code": "chat_access_denied"}
    assert "messages" not in body and "status" not in body


@pytest.mark.parametrize("name", ROUTES)
def test_an_unknown_id_is_404(access, monkeypatch, name):
    body, status, _ = _call(access, monkeypatch, name, None, OTHER)
    assert status == 404 and body == {"error": "Chat not found"}


@pytest.mark.parametrize("name", ROUTES)
def test_someone_allowed_to_audit_chats_can_open_it(access, monkeypatch, name):
    access["auditor"] = True
    _, status, _ = _call(access, monkeypatch, name, ROUTES[name](OWNER), OTHER)
    assert status == 200


@pytest.mark.parametrize("name", ROUTES)
def test_an_incident_chat_follows_incidents_read(access, monkeypatch, name):
    row = ROUTES[name](OWNER, incident_linked=True)
    _, status, _ = _call(access, monkeypatch, name, row, OTHER)
    assert status == 200 and ("incidents", "read") in access["checked"]
    access["grants"].discard(("incidents", "read"))
    _, status, _ = _call(access, monkeypatch, name, row, OTHER)
    assert status == 403


@pytest.mark.parametrize("name", ROUTES)
def test_an_action_run_chat_follows_actions_read(access, monkeypatch, name):
    row = ROUTES[name](OWNER, action_run=True)
    _, status, _ = _call(access, monkeypatch, name, row, OTHER)
    assert status == 200
    access["grants"].discard(("actions", "read"))
    _, status, _ = _call(access, monkeypatch, name, row, OTHER)
    assert status == 403


def test_incident_link_covers_the_incident_rca_session():
    from utils.auth.viewer_run import CHAT_SCOPE_SQL

    # The RCA session is reached through incidents.aurora_chat_session_id, which
    # the chat row itself may not point back to.
    assert "cs.incident_id IS NOT NULL" in CHAT_SCOPE_SQL
    assert "i.aurora_chat_session_id::text = cs.id" in CHAT_SCOPE_SQL


def test_a_failed_permission_lookup_fails_closed(access, monkeypatch):
    def boom(*a):
        raise RuntimeError("enforcer down")
    monkeypatch.setattr("utils.auth.enforcer.enforce_with_reload", boom)
    access["auditor"] = True
    row = _session_row(OWNER, incident_linked=True)
    _, status, _ = _call(access, monkeypatch, "get_chat_session", row, OTHER)
    assert status == 403


@pytest.mark.parametrize("auditor, filters_by_user", [(False, True), (True, False)])
def test_org_wide_session_list_is_only_for_auditors(access, monkeypatch, auditor, filters_by_user):
    access["auditor"] = auditor
    _, status, cursor = _call(access, monkeypatch, "get_chat_sessions", None, OTHER, "/sessions?scope=org")
    sql, params = cursor.execute.call_args.args
    assert status == 200 and ("cs.user_id = %s" in sql) is filters_by_user
    assert (OTHER in params) is filters_by_user


def test_the_websocket_refuses_to_continue_someone_elses_chat():
    # Sending into another user's chat would load its history into the agent,
    # which could then repeat it. Incident chats keep their incidents:write rule.
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "main_chatbot.py").read_text()
    assert "SELECT incident_id, user_id FROM chat_sessions WHERE id = %s AND org_id = %s" in source
    assert "if row and not row[0] and row[1] != user_id:" in source
    assert '"data": {"text": CHAT_ACCESS_DENIED}' in source


# --- shared with the org -----------------------------------------------------

SYSTEM_HISTORY = [
    {"sender": "system", "text": "You are Aurora. SECRET PROMPT"},
    {"sender": "user", "text": "hello", "system_prompt": "SECRET PROMPT"},
    {"sender": "bot", "text": "scaffold", "is_rca_scaffold": True},
    {"sender": "bot", "text": "the answer"},
]


@pytest.mark.parametrize("name", ROUTES)
@pytest.mark.parametrize("admin", [False, True])
def test_a_private_chat_is_unchanged_for_every_role(access, monkeypatch, name, admin):
    # With the audit rule off (its own tests cover it), no role opens a chat
    # that is not shared: the new column changes nothing for private chats.
    access["admin"] = admin
    _, status, _ = _call(access, monkeypatch, name, ROUTES[name](OWNER, org_shared=False), OTHER)
    assert status == 403


@pytest.mark.parametrize("name", ROUTES)
def test_a_chat_shared_with_the_org_opens_for_any_member(access, monkeypatch, name):
    _, status, _ = _call(access, monkeypatch, name, ROUTES[name](OWNER, org_shared=True), OTHER)
    assert status == 200 and ("chat", "read") in access["checked"]


@pytest.mark.parametrize("name", ROUTES)
def test_a_shared_chat_still_needs_chat_read(access, monkeypatch, name):
    access["grants"].discard(("chat", "read"))
    _, status, _ = _call(access, monkeypatch, name, ROUTES[name](OWNER, org_shared=True), OTHER)
    assert status == 403


@pytest.mark.parametrize("name", ROUTES)
def test_a_shared_chat_is_never_looked_up_outside_the_callers_org(access, monkeypatch, name):
    # The lookup is scoped to the caller's org, so another org's member finds
    # nothing (RLS gives the same answer) and gets a 404, shared or not.
    _, _, cursor = _call(access, monkeypatch, name, ROUTES[name](OWNER, org_shared=True), OTHER)
    sql, params = cursor.execute.call_args.args
    assert "cs.org_id = %s" in sql and "org-1" in params
    body, status, _ = _call(access, monkeypatch, name, None, OTHER)
    assert status == 404 and body == {"error": "Chat not found"}


def test_a_slack_guest_cannot_open_a_shared_chat(access, monkeypatch):
    monkeypatch.setattr("utils.auth.connector_access.pinned_roles", lambda: ["viewer"])
    _, status, _ = _call(access, monkeypatch, "get_chat_session", _session_row(OWNER, org_shared=True), OTHER)
    assert status == 403


def test_a_shared_view_hides_the_system_prompt_and_internal_messages(access, monkeypatch):
    row = _session_row(OWNER, org_shared=True, messages=[dict(m) for m in SYSTEM_HISTORY])
    body, status, _ = _call(access, monkeypatch, "get_chat_session", row, OTHER)
    assert status == 200
    assert "SECRET PROMPT" not in str(body)
    assert [m["text"] for m in body["messages"]] == ["hello", "the answer"]
    assert body["is_own"] is False and body["visibility"] == "org"
    assert body["pending_turn"] is None and body["can_share"] is False

    row = ROUTES["get_chat_messages"](OWNER, org_shared=True, messages=[dict(m) for m in SYSTEM_HISTORY])
    body, status, _ = _call(access, monkeypatch, "get_chat_messages", row, OTHER)
    assert status == 200 and "SECRET PROMPT" not in str(body)


def test_the_owner_sees_their_chat_unchanged(access, monkeypatch):
    row = _session_row(OWNER, messages=[dict(m) for m in SYSTEM_HISTORY])
    body, status, _ = _call(access, monkeypatch, "get_chat_session", row, OWNER)
    assert status == 200 and len(body["messages"]) == len(SYSTEM_HISTORY)
    assert body["visibility"] == "private" and body["can_share"] is True
    assert body["pending_turn"] == {"card": 1}


# --- changing visibility -----------------------------------------------------

def _set(access, monkeypatch, caller, owner=OWNER, visibility="org", previous="private", audit=None):
    audit = audit if audit is not None else []
    monkeypatch.setattr(access["routes"], "record_audit_event", lambda *a, **k: audit.append(a))
    return _call(access, monkeypatch, "set_chat_visibility", (owner, previous) if owner else None, caller,
                 json={"visibility": visibility})


@pytest.mark.parametrize("visibility", ["org", "private"])
def test_the_owner_can_share_and_unshare(access, monkeypatch, visibility):
    body, status, cursor = _set(access, monkeypatch, OWNER, visibility=visibility)
    assert status == 200 and body == {"id": "sess-1", "visibility": visibility}
    sql, params = cursor.execute.call_args.args
    assert sql.strip().startswith("UPDATE chat_sessions SET visibility = %s")
    assert "updated_at" not in sql and params == (visibility, "sess-1", "org-1")


def test_an_admin_can_unshare_someone_elses_chat(access, monkeypatch):
    access["admin"] = True
    _, status, _ = _set(access, monkeypatch, OTHER, visibility="private", previous="org")
    assert status == 200


def test_an_admin_cannot_share_someone_elses_chat(access, monkeypatch):
    # Sharing widens who sees a chat: that is the owner's call, not an admin's.
    access["admin"] = True
    body, status, cursor = _set(access, monkeypatch, OTHER, visibility="org")
    assert status == 403 and body["code"] == "chat_share_denied"
    assert not any(c.args[0].strip().startswith("UPDATE") for c in cursor.execute.call_args_list)


def test_a_visibility_change_is_audited(access, monkeypatch):
    access["admin"] = True
    audit = []
    _, status, _ = _set(access, monkeypatch, OTHER, visibility="private", previous="org", audit=audit)
    assert status == 200
    (org, actor, action, kind, resource, detail, _req), = audit
    assert (org, actor, action, kind, resource) == ("org-1", OTHER, "change_chat_visibility", "chat_session", "sess-1")
    assert detail == {"from": "org", "to": "private", "owner_id": OWNER}


def test_a_refused_visibility_change_is_not_audited(access, monkeypatch):
    audit = []
    _, status, _ = _set(access, monkeypatch, OTHER, audit=audit)
    assert status == 403 and audit == []


@pytest.mark.parametrize("auditor", [False, True])
def test_other_members_cannot_change_visibility(access, monkeypatch, auditor):
    # An editor allowed to audit chats may read them, not share them.
    access["auditor"] = auditor
    body, status, cursor = _set(access, monkeypatch, OTHER)
    assert status == 403 and body["code"] == "chat_share_denied"
    assert not any(c.args[0].strip().startswith("UPDATE") for c in cursor.execute.call_args_list)


def test_a_slack_guest_cannot_change_visibility(access, monkeypatch):
    monkeypatch.setattr("utils.auth.connector_access.pinned_roles", lambda: ["viewer"])
    _, status, _ = _set(access, monkeypatch, OWNER)
    assert status == 403


def test_visibility_must_be_known(access, monkeypatch):
    body, status, _ = _set(access, monkeypatch, OWNER, visibility="public")
    assert status == 400


@pytest.mark.parametrize("body", [[1], "org", 7])
def test_a_body_that_is_not_an_object_is_400(access, monkeypatch, body):
    _, status, _ = _call(access, monkeypatch, "set_chat_visibility", (OWNER, "private"), OWNER, json=body)
    assert status == 400


def test_the_visibility_change_pins_rls_to_the_request_org(access, monkeypatch):
    seen = {}
    monkeypatch.setattr(access["routes"], "set_rls_context", lambda *a, **k: seen.update(k))
    _set(access, monkeypatch, OWNER)
    assert seen.get("org_id")


def test_visibility_of_an_unknown_chat_is_404(access, monkeypatch):
    _, status, _ = _set(access, monkeypatch, OWNER, owner=None)
    assert status == 404


# --- writes stay with the owner ----------------------------------------------

@pytest.mark.parametrize("name, method", [
    ("update_chat_session", "PUT"),
    ("delete_chat_session", "DELETE"),
    ("post_chat_message", "POST"),
    ("delete_all_chat_sessions", "DELETE"),
])
def test_every_chat_write_is_scoped_to_the_owner(access, name, method):
    # A shared chat is read-only for everyone but its owner: every query that
    # changes a chat keeps ``user_id = %s`` so sharing cannot widen it.
    import inspect

    source = inspect.getsource(getattr(access["routes"], name))
    writes = [chunk for chunk in source.split("cursor.execute(")[1:]
              if chunk.lstrip().lstrip("f").lstrip('"').lstrip().upper().startswith(("UPDATE", "DELETE"))]
    assert writes, name
    for chunk in writes:
        assert "user_id = %s" in chunk[:600], name
