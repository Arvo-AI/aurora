import secrets

from flask import Flask
import pytest


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("key", ["", "   "])
def test_a_missing_key_stops_startup_outside_dev(monkeypatch, environment, key):
    from utils.auth.internal_key import require_internal_secret
    monkeypatch.setenv("AURORA_ENV", environment)
    monkeypatch.setenv("INTERNAL_API_SECRET", key)
    with pytest.raises(RuntimeError, match="INTERNAL_API_SECRET"):
        require_internal_secret()


def test_an_unset_environment_counts_as_production(monkeypatch):
    from utils.auth.internal_key import require_internal_secret
    monkeypatch.delenv("AURORA_ENV", raising=False)
    monkeypatch.delenv("INTERNAL_API_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="INTERNAL_API_SECRET"):
        require_internal_secret()


def test_dev_starts_without_a_key_and_checks_nothing(monkeypatch):
    """An install that ran with AURORA_ENV=dev and no secret before keeps running."""
    from utils.auth.internal_key import require_internal_secret
    from utils.auth.internal_service import check_internal_service_secret
    monkeypatch.setenv("AURORA_ENV", "dev")
    monkeypatch.delenv("INTERNAL_API_SECRET", raising=False)
    assert require_internal_secret() == ""
    app = Flask(__name__)
    with app.test_request_context("/"):
        assert check_internal_service_secret("", exempt=False) is None
    with app.test_request_context("/"):
        assert check_internal_service_secret("", exempt=True) is None
    monkeypatch.setenv("AURORA_ENV", "production")
    with app.test_request_context("/"):
        assert check_internal_service_secret("", exempt=False)[1] == 403


@pytest.mark.parametrize("key", ["short", "a" * 31])
def test_a_key_an_install_already_uses_is_kept_whatever_its_length(monkeypatch, key):
    from utils.auth.internal_key import require_internal_secret
    from utils.auth.internal_service import check_internal_service_secret
    monkeypatch.setenv("AURORA_ENV", "production")
    monkeypatch.setenv("INTERNAL_API_SECRET", key)
    assert require_internal_secret() == key
    app = Flask(__name__)
    with app.test_request_context("/", headers={"X-Internal-Secret": key}):
        assert check_internal_service_secret(key, exempt=False) is None
    with app.test_request_context("/", headers={"X-Internal-Secret": key + "x"}):
        assert check_internal_service_secret(key, exempt=False)[1] == 403
    with app.test_request_context("/"):
        assert check_internal_service_secret(key, exempt=False)[1] == 403


def test_configured_key_accepts_only_a_matching_value(monkeypatch):
    from utils.auth.internal_key import require_internal_secret, matches_internal_secret
    key = secrets.token_urlsafe(32)
    monkeypatch.setenv("INTERNAL_API_SECRET", key)
    assert require_internal_secret() == key
    assert matches_internal_secret(key, key)
    assert not matches_internal_secret(key, secrets.token_urlsafe(32))
    assert not matches_internal_secret("", "")
