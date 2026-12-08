"""The debug routes must never hand a caller the request's headers.

A request that reaches the backend through the frontend proxy carries the
internal API secret in ``X-Internal-Secret`` and the caller's identity in
``X-User-ID`` / ``X-Org-ID``. Echoing headers back is how that secret leaves
the building, so these tests pin both routes to a response without them.
"""

from unittest.mock import patch

import pytest
from flask import Flask

SECRET = "internal-secret-value-that-must-not-leak"
PROXY_HEADERS = {
    "X-Internal-Secret": SECRET,
    "X-User-ID": "user-123",
    "X-Org-ID": "org-456",
    "Authorization": "Bearer caller-token-value",
    "Cookie": "session=caller-cookie-value",
}
HEADER_VALUES = (SECRET, "caller-token-value", "caller-cookie-value", "org-456")


@pytest.mark.parametrize("environment", ["production", "staging", "", "dev"])
def test_debug_routes_are_only_registered_in_dev(environment):
    from routes.debug import register_debug_routes

    app = Flask(__name__)
    register_debug_routes(app, environment)
    routes = {rule.rule for rule in app.url_map.iter_rules()}
    expected = {"/debug/user-info", "/test-endpoint"} if environment == "dev" else set()
    assert routes & {"/debug/user-info", "/test-endpoint"} == expected


@pytest.fixture
def client():
    from routes.debug.debug_routes import debug_util_bp

    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(debug_util_bp)
    return app.test_client()


def _assert_no_headers(response):
    body = response.get_data(as_text=True)
    for value in HEADER_VALUES:
        assert value not in body
    for name in PROXY_HEADERS:
        assert name.lower() not in body.lower()
    payload = response.get_json()
    assert "headers" not in payload
    assert "request_headers" not in payload


def test_test_endpoint_does_not_return_request_headers(client):
    response = client.get("/test-endpoint?probe=1", headers=PROXY_HEADERS)

    assert response.status_code == 200
    _assert_no_headers(response)
    assert response.get_json()["args"] == {"probe": "1"}


def test_debug_user_info_does_not_return_request_headers(client):
    with patch("utils.auth.rbac_decorators.get_user_id_from_request", return_value="user-123"), \
         patch("routes.debug.debug_routes.get_token_data", return_value={"access_token": "x"}):
        response = client.get("/debug/user-info", headers=PROXY_HEADERS)

    assert response.status_code == 200
    _assert_no_headers(response)
    payload = response.get_json()
    assert payload["user_id"] == "user-123"
    assert payload["token_keys"] == ["access_token"]
