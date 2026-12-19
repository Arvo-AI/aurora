"""The OCI routes: what is stored and under whom, and what a failure answers."""

import inspect
import sys

import pytest

from connectors.oci_connector import service

pytest.importorskip("flask")

USER = "11111111-2222-3333-4444-555555555555"
OWNER = "99999999-2222-3333-4444-555555555555"
OWNER_IN = {"org-of-this-request": OWNER}  # the owner is looked up in the org the request was authorized for
ADMIN_GRANT = ("connectors", "write")  # what this caller holds; the fixture answers "admin" from it
BLOB = {"tenancy_ocid": "ocid1.tenancy.oc1..t", "region": "us-ashburn-1", "private_key": "-----BEGIN PRIVATE KEY-----"}


@pytest.fixture
def routes(monkeypatch):
    # Imported fresh: other test modules swap `flask` in sys.modules, and a
    # routes module bound to an earlier copy would answer outside this app.
    for name in ("routes.oci.oci_routes", "routes.oci"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    from routes.oci import oci_routes

    oci_routes.stored, oci_routes.deleted = [], []
    monkeypatch.setattr(oci_routes, "resolve_org_id", lambda user_id: "org-of-this-request")
    monkeypatch.setattr(oci_routes, "get_token_owner_id", lambda user_id, provider, org_id: OWNER_IN[org_id])
    monkeypatch.setattr(oci_routes, "store_tokens_in_db",
                        lambda user_id, blob, provider, **kw: oci_routes.stored.append((user_id, blob, kw)))
    monkeypatch.setattr(oci_routes, "delete_user_secret",
                        lambda user_id, provider: oci_routes.deleted.append(user_id) or (True, 1))
    oci_routes.policy_calls = []
    monkeypatch.setattr("utils.auth.command_policy.ensure_oci_read_rule",
                        lambda *args: oci_routes.policy_calls.append(args) or "")
    monkeypatch.setattr("utils.auth.enforcer.enforce_with_reload",
                        lambda user_id, org_id, resource, action: (resource, action) == ADMIN_GRANT)
    monkeypatch.setattr(service, "connect", lambda body: (200, {"success": True, "notes": ["n"]}, dict(BLOB)))
    return oci_routes


def _call(view, method="POST", **request):
    import flask  # the copy the freshly imported routes module is bound to

    with flask.Flask(__name__).test_request_context("/", method=method, **request):
        response, status = inspect.unwrap(view)(USER)
        return status, response.get_json()


def _raises(error):
    def raiser(*args, **kwargs):
        raise error
    return raiser


def test_connect_overwrites_the_owners_secret_in_place(routes):
    assert _call(routes.oci_connect, json={}) == (200, {"success": True, "notes": ["n"]})
    # Under the owner's name, and in the org this request was authorized for.
    assert routes.stored == [(OWNER, BLOB, {"org_id": "org-of-this-request", "schedule_prediscovery": False})]
    assert routes.deleted == []


@pytest.mark.parametrize("policy, notes", [
    (lambda *args: "added", lambda routes: ["n", routes.POLICY_RULE_ADDED]),
    (lambda *args: "needed", lambda routes: ["n", routes.POLICY_RULE_NEEDED]),
    (_raises(RuntimeError("postgres://user:hunter2@db/aurora")), lambda routes: ["n", routes.POLICY_RULE_FAILED]),
])
def test_the_policy_step_is_reported_and_its_failure_does_not_fail_the_connect(routes, monkeypatch, caplog,
                                                                               policy, notes):
    monkeypatch.setattr("utils.auth.command_policy.ensure_oci_read_rule", policy)
    status, payload = _call(routes.oci_connect, json={})
    assert (status, payload["notes"]) == (200, notes(routes))
    assert len(routes.stored) == 1
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize("grant, may_edit", [(("connectors", "write"), False), (("admin", "access"), True)])
def test_only_someone_who_may_edit_the_command_policy_adds_its_rule(routes, monkeypatch, grant, may_edit):
    # Connecting needs "connectors" write; the command policy is edited with "admin" access.
    monkeypatch.setattr(sys.modules[__name__], "ADMIN_GRANT", grant)
    _call(routes.oci_connect, json={})
    assert routes.policy_calls == [(USER, "org-of-this-request", may_edit)]


def test_a_refused_connect_is_passed_through_and_stores_nothing(routes, monkeypatch):
    monkeypatch.setattr(service, "connect", lambda body: (401, {"error": service.REJECTED}, None))
    assert _call(routes.oci_connect, json={}) == (401, {"error": service.REJECTED})
    assert routes.stored == []


def test_a_failed_store_fails_the_connect_and_says_nothing_of_the_cause(routes, monkeypatch, caplog):
    monkeypatch.setattr(routes, "store_tokens_in_db", _raises(RuntimeError("vault down: -----BEGIN PRIVATE KEY-----")))
    status, payload = _call(routes.oci_connect, json={})
    assert status == 500
    assert "PRIVATE KEY" not in str(payload) + caplog.text
    assert routes.deleted == []


def test_nothing_is_stored_when_the_owner_of_the_connection_cannot_be_looked_up(routes, monkeypatch):
    # Storing under the caller's name instead would strand the key the owner's secret holds.
    monkeypatch.setattr(routes, "get_token_owner_id", _raises(RuntimeError("database unavailable")))
    status, _payload = _call(routes.oci_connect, json={})
    assert (status, routes.stored) == (500, [])


@pytest.mark.parametrize("request_args", [
    {"data": b"not json", "content_type": "application/json"},
    {"json": ["not", "an", "object"]},
    {"data": b"{}", "content_type": "text/plain"},
])
def test_a_body_that_is_not_a_json_object_never_reaches_the_connect_flow(routes, monkeypatch, request_args):
    monkeypatch.setattr(service, "connect", _raises(AssertionError("must not be called")))
    assert _call(routes.oci_connect, **request_args)[0] == 400


def test_an_oversized_body_is_refused_unread(routes, monkeypatch):
    monkeypatch.setattr(service, "connect", _raises(AssertionError("must not be called")))
    body = b'{"privateKey": "' + b"A" * routes.MAX_BODY_BYTES + b'"}'
    assert _call(routes.oci_connect, data=body, content_type="application/json")[0] == 413


def test_status_answers_named_fields_only_and_not_connected_on_an_error(routes, monkeypatch):
    monkeypatch.setattr(routes, "get_token_data", lambda user_id, provider: dict(BLOB))
    status, payload = _call(routes.oci_status, "GET")
    assert (status, payload["connected"], payload["region"]) == (200, True, "us-ashburn-1")
    assert "PRIVATE KEY" not in str(payload)
    monkeypatch.setattr(routes, "get_token_data", _raises(RuntimeError("vault down")))
    assert _call(routes.oci_status, "GET") == (200, {"connected": False})


def test_disconnect_deletes_without_loading_the_key_and_reports_a_failed_delete(routes, monkeypatch):
    monkeypatch.setattr(routes, "get_token_data", _raises(AssertionError("disconnect must not load the stored key")))
    assert _call(routes.oci_disconnect) == (200, {"success": True})
    assert routes.deleted == [USER]
    monkeypatch.setattr(routes, "delete_user_secret", lambda user_id, provider: (False, 0))
    assert _call(routes.oci_disconnect) == (500, {"error": "Oracle Cloud could not be disconnected. Please try again."})
    # The row is gone but the key is not: trying again would find nothing and report success.
    monkeypatch.setattr(routes, "delete_user_secret", lambda user_id, provider: (False, 1))
    assert _call(routes.oci_disconnect) == (500, {"error": routes.KEY_NOT_REMOVED})
