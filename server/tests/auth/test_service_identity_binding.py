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
    for value in ("fixture", shared):
        monkeypatch.setenv("CHAT_WS_SIGNING_KEY", value)
        with pytest.raises(RuntimeError):
            chat_signing_key()
    separate = secrets.token_urlsafe(32)
    monkeypatch.setenv("CHAT_WS_SIGNING_KEY", separate)
    assert chat_signing_key() == separate


def test_an_install_without_a_chat_key_keeps_the_key_it_had(monkeypatch):
    """Upgrading must not need a new setting: the earlier derived key still signs and verifies."""
    import jwt, time
    from utils.auth.chat_token import chat_signing_key, decode_ws_token
    shared = secrets.token_urlsafe(32)
    monkeypatch.setenv("INTERNAL_API_SECRET", shared)
    for unset in ("", "  "):
        monkeypatch.setenv("CHAT_WS_SIGNING_KEY", unset)
        assert chat_signing_key() == shared + "aurora:ws-token-signing"
    monkeypatch.delenv("CHAT_WS_SIGNING_KEY")
    key = chat_signing_key()
    assert key == shared + "aurora:ws-token-signing"
    now = int(time.time())
    token = jwt.encode({"userId": "u", "orgId": "o", "aud": "chatbot-ws", "jti": "j", "iat": now, "exp": now + 60},
                       key, algorithm="HS256")
    assert decode_ws_token(token, key)["userId"] == "u"
    with pytest.raises(jwt.InvalidTokenError):
        decode_ws_token(token, shared)


def test_no_chat_token_validates_when_no_key_exists(monkeypatch):
    import jwt
    from utils.auth.chat_token import chat_signing_key, decode_ws_token
    monkeypatch.delenv("INTERNAL_API_SECRET", raising=False)
    monkeypatch.delenv("CHAT_WS_SIGNING_KEY", raising=False)
    assert chat_signing_key() == ""
    with pytest.raises(jwt.InvalidTokenError):
        decode_ws_token(jwt.encode({"aud": "chatbot-ws"}, "", algorithm="none"), "")
