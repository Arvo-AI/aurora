"""Check the backend membership decision and chat credential boundary with generated data."""
import secrets
import time
from unittest.mock import Mock

import jwt
import pytest
from flask import Flask, g, request


def test_only_chat_key_verifies_chat_token():
    from utils.auth.chat_token import decode_ws_token
    chat_key, api_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    claims = {"aud": "chatbot-ws", "exp": int(time.time()) + 120, "iat": int(time.time()),
              "jti": "fixture-id", "userId": "fixture-user", "orgId": "fixture-org"}
    token = jwt.encode(claims, chat_key, algorithm="HS256")
    assert decode_ws_token(token, chat_key)["orgId"] == "fixture-org"
    with pytest.raises(jwt.InvalidTokenError):
        decode_ws_token(token, api_key)


@pytest.mark.parametrize(("stored", "claimed", "status"), [
    (("sample-org",), "sample-org", 200), (("other-org",), "sample-org", 403),
    (None, "sample-org", 401), ((None,), None, 200), (("sample-org",), None, 200),
])
def test_membership_uses_database_before_applying_claim(monkeypatch, stored, claimed, status):
    from utils.auth import internal_service
    app = Flask(__name__)
    lookup = Mock(return_value=stored)
    def audited_lookup(user):
        assert "X-Org-ID" not in request.headers
        member = lookup(user)
        return (member[0], "Fixture" if member[0] else None, True, False, False) if member else None
    monkeypatch.setattr(internal_service, "lookup_user_membership", audited_lookup)
    app.before_request(lambda: internal_service.bind_request_organization(Mock()))
    @app.get("/sample", endpoint="auth.get_current_user")
    def sample():
        return g._org_id_resolved or ""
    headers = {"X-User-ID": "fixture-user"}
    if claimed:
        headers["X-Org-ID"] = claimed
    response = app.test_client().get("/sample", headers=headers)
    assert response.status_code == status
    if status == 200:
        assert response.text == (stored[0] or "")
    lookup.assert_called_once_with("fixture-user")



def test_chat_key_must_be_independent(monkeypatch):
    from utils.auth.chat_token import chat_signing_key
    shared = secrets.token_urlsafe(32)
    monkeypatch.setenv("INTERNAL_API_SECRET", shared)
    for value in ("", "fixture", shared):
        monkeypatch.setenv("CHAT_WS_SIGNING_KEY", value)
        with pytest.raises(RuntimeError):
            chat_signing_key()
    separate = secrets.token_urlsafe(32)
    monkeypatch.setenv("CHAT_WS_SIGNING_KEY", separate)
    assert chat_signing_key() == separate
