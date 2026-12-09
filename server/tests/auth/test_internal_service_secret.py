import pytest
from flask import Flask, g, request

from utils.auth.internal_service import check_internal_service_secret


@pytest.fixture
def app():
    app = Flask(__name__)
    app.config["TEST_SERVICE_KEY"] = "fixture-current"

    @app.before_request
    def authenticate():
        return check_internal_service_secret(
            app.config["TEST_SERVICE_KEY"],
            exempt=request.path == "/public" or request.method == "OPTIONS",
        )

    @app.route("/private", methods=["GET", "OPTIONS"], provide_automatic_options=False)
    @app.get("/public")
    def handler():
        return {
            "present_after_auth": "X-Internal-Secret" in request.headers,
            "present_at_entry": g.had_internal_secret_header,
            "user": request.headers.get("X-User-ID"),
        }

    return app


@pytest.mark.parametrize("key", [None, "fixture-old", "wrong", "é"])
def test_protected_routes_reject_missing_and_obsolete_keys(app, key):
    headers = {"X-Internal-Secret": key} if key is not None else {}
    assert app.test_client().get("/private", headers=headers).status_code == 403


@pytest.mark.parametrize("method,path", [("GET", "/private"), ("GET", "/public"), ("OPTIONS", "/private")])
def test_handlers_cannot_read_the_secret_after_authentication(app, method, path):
    response = app.test_client().open(path, method=method, headers={
        "X-Internal-Secret": "fixture-current", "X-User-ID": "fixture-user",
    })
    assert response.status_code == 200
    assert response.get_json() == {
        "present_at_entry": True, "present_after_auth": False, "user": "fixture-user",
    }


def test_local_dev_and_public_routes_preserve_header_presence_only(app):
    assert app.test_client().get("/public").get_json()["present_at_entry"] is False
    app.config["TEST_SERVICE_KEY"] = ""
    result = app.test_client().get("/private", headers={"X-Internal-Secret": "unused"})
    assert result.status_code == 200
    assert result.get_json()["present_after_auth"] is False
