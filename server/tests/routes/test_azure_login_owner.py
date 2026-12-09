import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

from flask import Flask, g


def test_azure_storage_uses_authenticated_user_and_organization(monkeypatch):
    # The server CI omits the optional provider SDK. All provider calls are mocked.
    identity = ModuleType("azure.identity")
    identity.ClientSecretCredential = Mock()
    monkeypatch.setitem(sys.modules, "azure.identity", identity)
    from connectors.azure_connector import auth
    from routes.azure import azure_routes

    app = Flask(__name__)
    app.secret_key = "test-session"
    app.register_blueprint(azure_routes.azure_bp)
    actors = {"member-a": "org-a", "member-b": "org-b"}

    @app.before_request
    def bind_fixture_session():
        g._org_id_resolved = actors["member-a"]

    decorator = azure_routes.azure_login_route.__globals__
    monkeypatch.setitem(decorator, "get_user_id_from_request", lambda: "member-a")
    monkeypatch.setitem(decorator, "get_org_id_from_request", lambda: g._org_id_resolved)
    monkeypatch.setitem(decorator, "enforce_with_reload", lambda *args: True)
    monkeypatch.setattr(azure_routes, "get_org_id_from_request", lambda: g._org_id_resolved)
    credential = Mock()
    credential.get_token.return_value = SimpleNamespace(token="fixture", expires_on=1)
    monkeypatch.setattr(auth, "ClientSecretCredential", lambda **kw: credential)
    monkeypatch.setattr(auth, "fetch_subscriptions", lambda token: [
        {"state": "Enabled", "subscriptionId": "fixture-sub", "displayName": "test"},
    ])
    store = Mock()
    metadata = Mock()
    monkeypatch.setattr(auth, "store_tokens_in_db", store)
    monkeypatch.setattr(auth, "save_connection_metadata", metadata)
    monkeypatch.setattr(auth, "get_all_user_connections", lambda *a, **kw: [])
    response = app.test_client().post("/azure/login", json={
        "userId": "member-b", "orgId": "org-b", "tenantId": "fixture-tenant",
        "clientId": "fixture-client", "clientSecret": "fixture",
    })
    assert response.status_code == 200
    assert store.call_args.args[0] == "member-a"
    assert store.call_args.kwargs["org_id"] == actors["member-a"]
    assert metadata.call_args.args[0] == "member-a"
