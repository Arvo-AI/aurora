"""Exercise the connector handshake in isolation with a disposable state store."""
from unittest.mock import Mock

import pytest
from flask import Flask

@pytest.fixture
def state_cache(monkeypatch):
    from utils.auth import oauth2_state_cache as cache
    values = {}
    client = Mock()
    client.setex.side_effect = lambda key, ttl, value: values.__setitem__(key, value)
    client.getdel.side_effect = lambda key: values.pop(key, None)
    monkeypatch.setattr(cache, "redis_client", client)
    monkeypatch.setenv("FLASK_SECRET_KEY", "fixture-signing-key")
    return cache, client


@pytest.mark.parametrize("provider", ["slack", "pagerduty", "gcp"])
def test_connect_state_scopes_expiry_and_consumption(state_cache, provider):
    cache, client = state_cache
    with Flask(__name__).app_context():
        first = cache.issue_connector_state(provider, "fixture-user", "fixture-org")
        second = cache.issue_connector_state(provider, "fixture-user", "fixture-org")
        assert first != second
        assert client.setex.call_args.args[1] == 600
        assert cache.consume_connector_state("another-provider", first) is None
        assert cache.consume_connector_state(provider, first) == ("fixture-user", "fixture-org")
        assert cache.consume_connector_state(provider, first) is None
        assert cache.consume_connector_state(provider, "unsigned-fixture") is None


def test_expired_connector_state_is_rejected_before_storage_lookup(state_cache, monkeypatch):
    import itsdangerous.timed
    cache, client = state_cache
    with Flask(__name__).app_context():
        monkeypatch.setattr(itsdangerous.timed.TimestampSigner, "get_timestamp", lambda self: 1_000)
        token = cache.issue_connector_state("gcp", "fixture-user", "fixture-org")
        monkeypatch.setattr(itsdangerous.timed.TimestampSigner, "get_timestamp", lambda self: 1_601)
        assert cache.consume_connector_state("gcp", token) is None
        client.getdel.assert_not_called()



@pytest.mark.parametrize(("current_org", "can_write", "authorized"), [
    ("fixture-org", True, True), ("new-org", True, False), ("fixture-org", False, False),
])
def test_callback_rechecks_membership_and_write_permission(state_cache, monkeypatch, current_org, can_write, authorized):
    from utils.auth import enforcer, stateless_auth
    cache, _ = state_cache
    lookup = Mock(return_value=current_org)
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lookup)
    monkeypatch.setattr(enforcer, "enforce_with_reload", Mock(return_value=can_write))
    with Flask(__name__).app_context():
        token = cache.issue_connector_state("gcp", "fixture-user", "fixture-org")
        owner = cache.authorized_connector_owner("gcp", token)
    assert owner == (("fixture-user", "fixture-org") if authorized else None)
    lookup.assert_called_once_with("fixture-user", fresh=True)
