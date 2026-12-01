"""The endpoints the aurora CLI calls from a laptop.

They are reachable from outside with a Bearer token and nothing else, so the
cases here are the ways a caller could try to be someone they are not.
"""

import pytest
from flask import Flask

from services.laptop import accounts, channel, findings, store
from services.laptop.store import Install

INSTALL = Install(id="laptop-1", org_id="org-1", user_id="user-1", name="work-laptop")
TOKEN = store.TOKEN_PREFIX + "x" * 40


@pytest.fixture
def routes(monkeypatch):
    # The limiter module refuses to import without a storage URL; nothing connects to it here.
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    import routes.laptop.laptop_cli_routes as module

    monkeypatch.setenv("LAPTOP_RUNNER_ENABLED", "true")
    monkeypatch.setattr(store, "resolve_token", lambda token: INSTALL if token == TOKEN else None)
    monkeypatch.setattr(accounts, "claim_state", lambda org_id: accounts.ClaimState())
    return module


@pytest.fixture
def client(routes):
    app = Flask(__name__)
    app.register_blueprint(routes.laptop_cli_bp)
    return app.test_client()


AUTH = {"Authorization": "Bearer " + TOKEN}


def test_no_token_is_refused(client):
    response = client.post("/cli/v1/poll", json={})
    assert response.status_code == 401


def test_an_unknown_token_is_refused(client):
    response = client.post("/cli/v1/poll", json={}, headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


@pytest.mark.parametrize("header", ["X-User-ID", "X-Org-ID", "X-Internal-Secret"])
def test_identity_headers_are_refused_even_with_a_valid_token(client, header):
    # These are trusted elsewhere because the internal proxy sets them. Here the
    # caller is outside, so accepting them would let it name someone else's ids.
    response = client.post("/cli/v1/poll", json={}, headers={**AUTH, header: "anything"})
    assert response.status_code == 400


def test_the_switch_turns_every_endpoint_off(client, monkeypatch):
    monkeypatch.setenv("LAPTOP_RUNNER_ENABLED", "false")
    assert client.post("/cli/v1/poll", json={}, headers=AUTH).status_code == 404
    assert client.post("/cli/v1/accounts", json={}).status_code == 404


def test_an_unclaimed_workspace_past_its_time_stops_answering(client, monkeypatch):
    monkeypatch.setattr(accounts, "claim_state",
                        lambda org_id: accounts.ClaimState(unclaimed=True, expired=True))
    response = client.post("/cli/v1/poll", json={}, headers=AUTH)
    assert response.status_code == 410
    assert response.get_json()["code"] == "CLAIM_EXPIRED"


def test_a_poll_hands_results_in_and_commands_out_for_this_laptop_only(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(channel, "post_result", lambda install_id, result: seen.setdefault("results", []).append((install_id, result)) or True)
    monkeypatch.setattr(channel, "mark_live", lambda install_id: False)
    monkeypatch.setattr(channel, "next_commands", lambda install_id: [{"id": "a" * 32, "argv": ["aws", "s3", "ls"], "timeout_s": 30}] if install_id == "laptop-1" else [])
    monkeypatch.setattr(channel, "poll_interval_ms", lambda install_id: 400)

    response = client.post("/cli/v1/poll", json={"results": [{"id": "b" * 32, "exit_code": 0}]}, headers=AUTH)

    body = response.get_json()
    assert response.status_code == 200
    assert body["commands"][0]["argv"] == ["aws", "s3", "ls"]
    assert body["poll_ms"] == 400
    assert seen["results"] == [("laptop-1", {"id": "b" * 32, "exit_code": 0})]


def test_the_first_poll_after_being_away_starts_the_mapping_that_was_waiting(client, routes, monkeypatch):
    connected = []
    monkeypatch.setattr(channel, "next_commands", lambda install_id: [])
    monkeypatch.setattr(channel, "poll_interval_ms", lambda install_id: 2500)
    monkeypatch.setattr(routes.store, "touch", lambda install_id: None)
    monkeypatch.setattr(routes.onboarding, "on_connected", lambda install: connected.append(install.id))

    monkeypatch.setattr(channel, "mark_live", lambda install_id: True)
    assert client.post("/cli/v1/poll", json={}, headers=AUTH).status_code == 200
    assert connected == ["laptop-1"]

    # Every later poll of the same session is just a heartbeat.
    monkeypatch.setattr(channel, "mark_live", lambda install_id: False)
    assert client.post("/cli/v1/poll", json={}, headers=AUTH).status_code == 200
    assert connected == ["laptop-1"]


def test_a_poll_with_a_malformed_body_still_answers(client, monkeypatch):
    monkeypatch.setattr(channel, "mark_live", lambda install_id: False)
    monkeypatch.setattr(channel, "next_commands", lambda install_id: [])
    monkeypatch.setattr(channel, "poll_interval_ms", lambda install_id: 2500)
    response = client.post("/cli/v1/poll", data="not json", headers=AUTH)
    assert response.status_code == 200
    response = client.post("/cli/v1/poll", json={"results": "nope"}, headers=AUTH)
    assert response.status_code == 200


def test_accounts_are_not_created_unless_the_install_allows_it(client, monkeypatch):
    monkeypatch.delenv("LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED", raising=False)
    response = client.post("/cli/v1/accounts", json={"name": "x"})
    assert response.status_code == 403
    assert response.get_json()["code"] == "SIGNUP_REQUIRED"


def test_an_account_is_created_when_allowed_and_only_safe_fields_are_passed_on(client, monkeypatch):
    monkeypatch.setenv("LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED", "true")
    captured = {}
    monkeypatch.setattr(accounts, "create_unclaimed", lambda **kwargs: captured.update(kwargs) or {
        "token": TOKEN, "install_id": "laptop-1", "org_id": "org-1",
        "claim_url": "http://app/laptop/claim?code=c", "claim_expires_at": "2030-01-01T00:00:00+00:00"})

    response = client.post("/cli/v1/accounts", json={"name": "n" * 400, "platform": 7, "org_id": "someone-else"})

    assert response.status_code == 201
    assert len(captured["name"]) == 255 and captured["platform"] == ""
    assert "org_id" not in captured


def test_a_laptop_that_has_a_token_cannot_mint_another_account(client, monkeypatch):
    monkeypatch.setenv("LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED", "true")
    assert client.post("/cli/v1/accounts", json={}, headers=AUTH).status_code == 400


def test_findings_are_read_and_acknowledged_for_this_laptop(client, monkeypatch):
    monkeypatch.setattr(findings, "pending", lambda install: [{"id": "f1", "title": "api down"}] if install.id == "laptop-1" else [])
    acked = []
    monkeypatch.setattr(findings, "acknowledge", lambda install, ids: acked.append((install.id, ids)) or len(ids))

    assert client.get("/cli/v1/findings", headers=AUTH).get_json()["findings"][0]["title"] == "api down"
    assert client.post("/cli/v1/findings/ack", json={"ids": ["f1"]}, headers=AUTH).get_json() == {"acknowledged": 1}
    assert client.post("/cli/v1/findings/ack", json={"ids": "f1"}, headers=AUTH).get_json() == {"acknowledged": 0}
    assert acked == [("laptop-1", ["f1"]), ("laptop-1", [])]


def test_the_inventory_must_be_an_object(client):
    assert client.put("/cli/v1/inventory", json=["not", "an", "object"], headers=AUTH).status_code == 400


def test_a_laptop_can_disconnect_itself(client, monkeypatch):
    revoked = []
    monkeypatch.setattr(store, "revoke_self", lambda install: revoked.append(install.id))
    assert client.delete("/cli/v1/install", headers=AUTH).status_code == 200
    assert revoked == ["laptop-1"]
