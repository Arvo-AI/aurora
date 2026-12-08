import secrets

from flask import Flask
import pytest


@pytest.mark.parametrize("environment", ["dev", "staging", "production"])
@pytest.mark.parametrize("key", ["", "short", "a" * 31])
def test_service_configuration_fails_closed(monkeypatch, environment, key):
    from utils.auth.internal_key import require_internal_secret
    from utils.auth.internal_service import check_internal_service_secret
    monkeypatch.setenv("AURORA_ENV", environment)
    monkeypatch.setenv("INTERNAL_API_SECRET", key)
    with pytest.raises(RuntimeError, match="INTERNAL_API_SECRET"):
        require_internal_secret()
    app = Flask(__name__)
    with app.test_request_context("/", headers={"X-Internal-Secret":key}):
        assert check_internal_service_secret(key, exempt=False)[1] == 403


def test_configured_key_accepts_only_a_matching_value(monkeypatch):
    from utils.auth.internal_key import require_internal_secret, matches_internal_secret
    key = secrets.token_urlsafe(32)
    monkeypatch.setenv("INTERNAL_API_SECRET", key)
    assert require_internal_secret() == key
    assert matches_internal_secret(key, key)
    assert not matches_internal_secret(key, secrets.token_urlsafe(32))
    assert not matches_internal_secret("a" * 31, "a" * 31)
