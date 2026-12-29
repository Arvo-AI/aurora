"""The memory API's personal routes act on the caller's own notes, whatever the
Access tab says about org memory, and the org-memory edit gate says why it refused."""

import sys
from unittest.mock import MagicMock

import pytest

from services.memory import personal

ORG_ID = "org-test"
USER_ID = "viewer-test"
ENTRY_ID = "11111111-1111-1111-1111-111111111111"
HEADERS = {"X-User-ID": USER_ID, "X-Org-ID": ORG_ID}
ENTRY = {
    "id": ENTRY_ID, "title": "Style", "category": "personal", "description": None,
    "content": "Short answers.", "last_edited_by": "user", "last_edited_by_name": None,
    "updated_at": None, "is_protected": False,
}


@pytest.fixture
def client(monkeypatch):
    """The memory blueprint with auth and the database stubbed. Org memory edits
    are refused for the caller, as for a viewer."""
    pytest.importorskip("flask")
    # Evicted so the routes bind to this fixture's app; monkeypatch puts every
    # module back afterwards, so no later test meets a mocked one.
    for mod in [m for m in list(sys.modules) if m.startswith(("routes.", "utils.auth.rbac"))]:
        monkeypatch.delitem(sys.modules, mod)
    for heavy in ("celery_config", "celery", "routes.audit_routes"):
        if heavy not in sys.modules:
            monkeypatch.setitem(sys.modules, heavy, MagicMock())
    monkeypatch.setattr(sys.modules["routes.audit_routes"], "record_audit_event", MagicMock(), raising=False)

    from flask import Flask

    from routes.memory import routes as memory_routes
    from utils.auth import rbac_decorators as rbac

    monkeypatch.setattr(rbac, "get_user_id_from_request", lambda *a, **k: USER_ID)
    monkeypatch.setattr(rbac, "get_org_id_from_request", lambda *a, **k: ORG_ID)
    monkeypatch.setattr(rbac, "enforce_with_reload", lambda *a, **k: True)
    monkeypatch.setattr(rbac, "_audit_auth_failure", lambda *a, **k: None)
    monkeypatch.setattr(memory_routes, "get_org_id_from_request", lambda *a, **k: ORG_ID)
    monkeypatch.setattr(memory_routes, "set_rls_context", lambda *a, **k: ORG_ID)

    refusal = {"value": ("MEMORY_EDIT_DENIED", "You don't have access to modify memories as a viewer.")}
    monkeypatch.setattr("utils.auth.viewer_run.memory_edit_refusal", lambda *a, **k: refusal["value"])

    conn = MagicMock()
    pool = MagicMock()
    pool.get_user_connection.return_value.__enter__ = lambda s: conn
    pool.get_user_connection.return_value.__exit__ = lambda s, *a: False
    monkeypatch.setattr(memory_routes, "db_pool", pool)

    store = MagicMock()
    for name in ("list_entries", "get_entry", "create_entry", "update_entry", "delete_entry"):
        monkeypatch.setattr(personal, name, getattr(store, name))

    app = Flask(__name__)  # NOSONAR
    app.register_blueprint(memory_routes.memory_bp)
    test_client = app.test_client()
    test_client.store = store
    test_client.conn = conn
    test_client.refusal = refusal
    return test_client


def _owner(call):
    """The (org, owner) a storage call was made for."""
    return call.args[1], call.args[2]


def _statuses(client, entry_id):
    """What reading, changing and deleting one entry answer."""
    responses = (
        client.get(f"/personal/{entry_id}", headers=HEADERS),
        client.put(f"/personal/{entry_id}", json={"title": "x"}, headers=HEADERS),
        client.delete(f"/personal/{entry_id}", headers=HEADERS),
    )
    return [resp.status_code for resp in responses]


def test_list_returns_the_callers_entries_without_content(client):
    client.store.list_entries.return_value = [dict(ENTRY)]
    resp = client.get("/personal", headers=HEADERS)
    assert resp.status_code == 200
    assert resp.get_json()["entries"] == [{k: v for k, v in ENTRY.items() if k != "content"}]
    assert _owner(client.store.list_entries.call_args) == (ORG_ID, USER_ID)


def test_a_viewer_creates_edits_and_deletes_their_own_entry(client):
    client.store.create_entry.return_value = dict(ENTRY)
    created = client.post("/personal", json={"title": "Style", "content": "Short answers."}, headers=HEADERS)
    assert created.status_code == 201
    assert created.get_json() == {"id": ENTRY_ID}
    assert _owner(client.store.create_entry.call_args) == (ORG_ID, USER_ID)
    assert client.store.create_entry.call_args.kwargs == {"edited_by": "user"}

    client.store.update_entry.return_value = dict(ENTRY)
    updated = client.put(f"/personal/{ENTRY_ID}", json={"content": "Long answers."}, headers=HEADERS)
    assert updated.status_code == 200
    assert _owner(client.store.update_entry.call_args) == (ORG_ID, USER_ID)
    assert client.store.update_entry.call_args.kwargs == {"edited_by": "user", "content": "Long answers."}

    client.store.delete_entry.return_value = True
    deleted = client.delete(f"/personal/{ENTRY_ID}", headers=HEADERS)
    assert deleted.status_code == 200
    assert _owner(client.store.delete_entry.call_args) == (ORG_ID, USER_ID)
    assert client.conn.commit.call_count == 3


def test_an_entry_that_is_not_the_callers_is_not_found(client):
    # Storage filters on the owner, so another person's id comes back as nothing.
    client.store.get_entry.return_value = None
    client.store.update_entry.return_value = None
    client.store.delete_entry.return_value = False
    assert _statuses(client, ENTRY_ID) == [404, 404, 404]


def test_an_id_that_is_not_a_uuid_is_not_found_without_a_query(client):
    assert _statuses(client, "not-a-uuid") == [404, 404, 404]
    client.store.get_entry.assert_not_called()
    client.store.update_entry.assert_not_called()
    client.store.delete_entry.assert_not_called()


@pytest.mark.parametrize("code, status", [("conflict", 409), ("full", 409), ("invalid", 400), ("too_large", 400)])
def test_a_refused_write_carries_its_reason(client, code, status):
    client.store.create_entry.side_effect = personal.PersonalMemoryError(code, "why")
    resp = client.post("/personal", json={"title": "Style", "content": "x"}, headers=HEADERS)
    assert resp.status_code == status
    assert resp.get_json() == {"error": "why", "code": code}


def test_an_update_with_no_fields_is_rejected(client):
    resp = client.put(f"/personal/{ENTRY_ID}", json={"category": "runbook"}, headers=HEADERS)
    assert resp.status_code == 400
    client.store.update_entry.assert_not_called()


def test_org_memory_edit_refusal_says_why(client):
    resp = client.post("/entries", json={"category": "context", "title": "t", "content": "c"}, headers=HEADERS)
    assert resp.status_code == 403
    assert resp.get_json() == {
        "error": "You don't have access to modify memories as a viewer.",
        "code": "MEMORY_EDIT_DENIED",
    }


@pytest.mark.parametrize("code", ["MEMORY_SETTING_UNREADABLE", "MEMORY_ORG_UNKNOWN"])
def test_a_check_that_could_not_be_made_is_not_a_403(client, code):
    client.refusal["value"] = (code, "Try again shortly.")
    resp = client.post("/entries", json={"category": "context", "title": "t", "content": "c"}, headers=HEADERS)
    assert resp.status_code == 503
    assert resp.get_json() == {"error": "Try again shortly.", "code": code}


def test_a_failure_answers_500_without_its_detail(client):
    client.store.list_entries.side_effect = RuntimeError("SENTINEL-7f3a relation missing")

    response = client.get("/personal", headers=HEADERS)

    assert response.status_code == 500
    assert "SENTINEL" not in response.get_data(as_text=True)


def test_a_caller_with_no_org_is_refused_before_any_read(client, monkeypatch):
    from routes.memory import routes as memory_routes

    monkeypatch.setattr(memory_routes, "get_org_id_from_request", lambda *a, **k: None)

    assert client.get("/personal", headers=HEADERS).status_code == 403
    assert client.store.list_entries.call_count == 0
