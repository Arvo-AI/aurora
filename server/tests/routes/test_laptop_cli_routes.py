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
    monkeypatch.setattr(accounts, "created_last_hour", lambda: 0)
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
    # A body that is JSON but not an object: a list, a string.
    assert client.post("/cli/v1/poll", json=["results"], headers=AUTH).status_code == 200
    assert client.post("/cli/v1/poll", json="results", headers=AUTH).status_code == 200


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


def _creating(monkeypatch, made_this_hour):
    monkeypatch.setenv("LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED", "true")
    created = []
    monkeypatch.setattr(accounts, "created_last_hour", lambda: made_this_hour)
    monkeypatch.setattr(accounts, "create_unclaimed", lambda **kwargs: created.append(kwargs) or {
        "token": TOKEN, "install_id": "laptop-1", "org_id": "org-1",
        "claim_url": "http://app/laptop/claim?code=c", "claim_expires_at": "2030-01-01T00:00:00+00:00"})
    return created


def test_the_install_stops_creating_workspaces_at_its_hourly_limit(client, monkeypatch):
    created = _creating(monkeypatch, made_this_hour=50)
    # Whatever address the caller claims to come from, the count is the install's own.
    response = client.post("/cli/v1/accounts", json={"name": "x"}, headers={"X-Forwarded-For": "203.0.113.9"})
    assert response.status_code == 429
    assert response.get_json()["code"] == "TRY_LATER"
    assert "aurora setup --token" in response.get_json()["error"]
    assert created == []


def test_one_under_the_hourly_limit_still_creates(client, monkeypatch):
    created = _creating(monkeypatch, made_this_hour=49)
    assert client.post("/cli/v1/accounts", json={"name": "x"}).status_code == 201
    assert len(created) == 1


@pytest.mark.parametrize("setting,made,status", [
    ("5", 5, 429), ("5", 4, 201),
    # A setting that is not a number, or is zero or less, does not turn the limit off.
    ("many", 50, 429), ("0", 1, 429), ("-3", 1, 429),
])
def test_the_hourly_limit_is_a_setting(client, monkeypatch, setting, made, status):
    _creating(monkeypatch, made_this_hour=made)
    monkeypatch.setenv("LAPTOP_MAX_NEW_ACCOUNTS_PER_HOUR", setting)
    assert client.post("/cli/v1/accounts", json={"name": "x"}).status_code == status


def test_when_the_count_cannot_be_read_nothing_is_created(client, monkeypatch):
    created = _creating(monkeypatch, made_this_hour=0)

    def away():
        raise RuntimeError("database is away")

    monkeypatch.setattr(accounts, "created_last_hour", away)
    assert client.post("/cli/v1/accounts", json={"name": "x"}).status_code == 500
    assert created == []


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
    response = client.delete("/cli/v1/install", headers=AUTH)
    assert response.status_code == 200
    assert revoked == ["laptop-1"]


# ---------------------------------------------------------------------------
# aurora claim: a fresh link, and aurora status: where the laptop belongs
# ---------------------------------------------------------------------------


LINK = {"claim_url": "http://app/laptop/claim?code=fresh", "claim_link_expires_at": "2030-01-01T01:00:00+00:00"}


def test_a_laptop_gets_a_fresh_claim_link_for_its_own_workspace(client, monkeypatch):
    asked = []
    monkeypatch.setattr(accounts, "new_claim_link", lambda org_id: asked.append(org_id) or dict(LINK))
    response = client.post("/cli/v1/claim-link", headers=AUTH)
    assert (response.status_code, response.get_json()) == (200, LINK)
    assert asked == ["org-1"]  # the org of the token, never one the caller names


def test_a_workspace_past_its_time_still_gets_a_claim_link(client, monkeypatch):
    """It answers nothing else (410), and claiming is how it starts answering again."""
    monkeypatch.setattr(accounts, "claim_state",
                        lambda org_id: accounts.ClaimState(unclaimed=True, expired=True))
    monkeypatch.setattr(accounts, "new_claim_link", lambda org_id: dict(LINK))
    assert client.post("/cli/v1/poll", json={}, headers=AUTH).status_code == 410
    assert client.post("/cli/v1/claim-link", headers=AUTH).status_code == 200


def test_no_claim_link_without_a_token_or_for_a_workspace_that_belongs_to_someone(client, monkeypatch):
    monkeypatch.setattr(accounts, "new_claim_link", lambda org_id: None)
    assert client.post("/cli/v1/claim-link").status_code == 401
    assert client.post("/cli/v1/claim-link", headers={"Authorization": "Bearer nope"}).status_code == 401
    response = client.post("/cli/v1/claim-link", headers=AUTH)
    assert response.status_code == 409 and response.get_json()["code"] == "NOT_UNCLAIMED"


def test_status_tells_the_laptop_which_org_it_is_in_and_whose_it_is(client, routes, monkeypatch):
    monkeypatch.setattr(routes, "_check_counts", lambda install: {"watching": 2, "failing": 0})
    monkeypatch.setattr(accounts, "belongs_to", lambda install: {"org": "Acme", "owner": "ana@example.com"})
    body = client.get("/cli/v1/status", headers=AUTH).get_json()
    assert (body["claimed"], body["org"], body["owner"], body["shared"]) == (True, "Acme", "ana@example.com", False)

    # Unclaimed: the owner is a placeholder nobody can sign in as, so no name is given.
    monkeypatch.setattr(accounts, "claim_state", lambda org_id: accounts.ClaimState(unclaimed=True))
    body = client.get("/cli/v1/status", headers=AUTH).get_json()
    assert (body["claimed"], body["owner"]) == (False, "")


@pytest.mark.parametrize("version, checks", [
    ("legacy", {"watching": 2, "failing": 0}), ("actions", None), ("off", None),
])
def test_status_counts_checks_on_legacy_monitoring_only(client, routes, monkeypatch, version, checks):
    monkeypatch.setenv("MONITORING_VERSION", version)
    monkeypatch.setattr(routes, "_check_counts", lambda install: {"watching": 2, "failing": 0})
    monkeypatch.setattr(accounts, "belongs_to", lambda install: {"org": "Acme", "owner": "ana@example.com"})
    assert client.get("/cli/v1/status", headers=AUTH).get_json()["checks"] == checks
