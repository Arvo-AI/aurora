"""Laptops as a signed-in person sees them: every laptop of the organization is
listed with its owner, and only the owner decides whether it is shared."""

import contextlib
from datetime import datetime, timezone

import pytest

from routes import connector_status as status
from routes.laptop import laptop_routes as routes
from services.laptop.store import Install

ORG = "org-1"
ANA, BEN, VIEWER = "ana", "ben", "viewer"
ANAS = "11111111-1111-4111-8111-111111111111"
BENS = "22222222-2222-4222-8222-222222222222"
NOBODYS = "33333333-3333-4333-8333-333333333333"


def _install(install_id, owner, shared=False):
    return Install(
        id=install_id, org_id=ORG, user_id=owner, name="%s's laptop" % owner, shared=shared,
        inventory={"tools": [
            {"id": "aws", "runnable": True, "accounts": [{"name": "work", "in_scope": True}]},
            {"id": "terraform", "label": "Terraform", "runnable": False},
        ]},
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        last_seen_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )


class FakeStore:
    """The store's rules in memory."""

    def __init__(self):
        self.installs = {ANAS: _install(ANAS, ANA), BENS: _install(BENS, BEN, shared=True)}
        self.fail = False

    def org_installs(self, user_id, org_id):
        return [install for install in self.installs.values() if install.org_id == org_id]

    def owner_names(self, user_ids):
        return {ANA: "Ana", BEN: "ben@example.com"}

    @contextlib.contextmanager
    def org_cursor(self, user_id, org_id):
        if self.fail:
            raise RuntimeError("database is away")
        yield org_id

    def owner_of(self, cursor, org_id, install_id):
        install = self.installs.get(install_id)
        return install.user_id if install and install.org_id == org_id == cursor else None

    def set_shared(self, cursor, org_id, install_id, owner_id, shared):
        install = self.installs[install_id]
        assert install.user_id == owner_id
        self.installs[install_id] = Install(**{**install.__dict__, "shared": shared})
        return True


@pytest.fixture
def api(monkeypatch):
    """The routes over an in-memory store, with a caller that each test picks."""
    store = FakeStore()
    caller = {"user_id": ANA, "org_id": ORG}

    def enforce(user_id, org_id, resource, action):
        assert resource == "connectors"
        return action == "read" or user_id != VIEWER

    # See tests/routes/text/test_rca_phones.py: Flask may have been reloaded
    # since the RBAC wrapper was imported, so everything is pointed at one copy.
    import flask

    rbac_globals = routes.list_laptops.__globals__
    for name, value in {
        "get_user_id_from_request": lambda: caller["user_id"],
        "get_org_id_from_request": lambda: caller["org_id"],
        "enforce_with_reload": enforce,
        "_audit_auth_failure": lambda *args, **kwargs: None,
        "request": flask.request,
        "jsonify": flask.jsonify,
    }.items():
        monkeypatch.setitem(rbac_globals, name, value)
    monkeypatch.setattr(routes, "request", flask.request)
    monkeypatch.setattr(routes, "jsonify", flask.jsonify)
    monkeypatch.setattr(routes, "get_org_id_from_request", lambda: caller["org_id"])
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "runner_enabled", lambda: True)
    monkeypatch.setattr(routes.channel, "live_ids", lambda ids: {ANAS} & set(ids))

    app = flask.Flask(__name__)
    app.add_url_rule("/api/laptops", view_func=routes.list_laptops, methods=["GET"])
    app.add_url_rule("/api/laptops/<install_id>", view_func=routes.share_laptop, methods=["PATCH"])
    client = app.test_client()

    def as_user(user_id, org_id=ORG):
        caller.update(user_id=user_id, org_id=org_id)
        return client

    return type("Api", (), {"store": store, "as_user": staticmethod(as_user)})


def test_every_laptop_of_the_org_is_listed_with_its_owner_and_whether_it_is_shared(api):
    listed = api.as_user(ANA).get("/api/laptops").get_json()
    assert listed["enabled"] is True
    mine, bens = listed["laptops"]
    assert (mine["id"], mine["owner"], mine["mine"], mine["shared"], mine["online"]) == (ANAS, "Ana", True, False, True)
    assert (bens["id"], bens["owner"], bens["mine"], bens["shared"], bens["online"]) == (
        BENS, "ben@example.com", False, True, False)
    assert mine["programs"] == [{"program": "aws", "inScope": ["work"]}]
    assert mine["foundNotRun"] == ["Terraform"]


def test_a_viewer_sees_the_laptops_and_changes_nothing(api):
    assert len(api.as_user(VIEWER).get("/api/laptops").get_json()["laptops"]) == 2
    assert api.as_user(VIEWER).patch("/api/laptops/%s" % ANAS, json={"shared": True}).status_code == 403
    assert api.store.installs[ANAS].shared is False


def test_the_owner_shares_a_laptop_and_stops_sharing_it(api):
    answer = api.as_user(ANA).patch("/api/laptops/%s" % ANAS, json={"shared": True})
    assert (answer.status_code, answer.get_json()) == (200, {"ok": True, "shared": True})
    assert api.store.installs[ANAS].shared is True
    api.as_user(ANA).patch("/api/laptops/%s" % ANAS, json={"shared": False})
    assert api.store.installs[ANAS].shared is False


def test_nobody_else_can_share_a_laptop_not_even_an_admin(api):
    answer = api.as_user(ANA).patch("/api/laptops/%s" % BENS, json={"shared": False})
    assert answer.status_code == 403
    assert "owner" in answer.get_json()["error"]
    assert api.store.installs[BENS].shared is True


def test_a_laptop_of_another_org_or_no_laptop_at_all_is_not_found(api):
    assert api.as_user(ANA).patch("/api/laptops/%s" % NOBODYS, json={"shared": True}).status_code == 404
    assert api.as_user(ANA, "org-2").patch("/api/laptops/%s" % ANAS, json={"shared": True}).status_code == 404
    assert api.store.installs[ANAS].shared is False


@pytest.mark.parametrize("body", [{}, {"shared": "yes"}, {"shared": 1}, {"shared": None}])
def test_shared_is_true_or_false_and_nothing_else(api, body):
    assert api.as_user(ANA).patch("/api/laptops/%s" % ANAS, json=body).status_code == 400
    assert api.store.installs[ANAS].shared is False


def test_a_database_that_is_away_changes_nothing(api):
    api.store.fail = True
    assert api.as_user(ANA).patch("/api/laptops/%s" % ANAS, json={"shared": True}).status_code == 500


# ---------------------------------------------------------------------------
# The Laptops connector card
# ---------------------------------------------------------------------------


def _laptops(monkeypatch, enabled, count):
    import services.laptop as laptop
    from services.laptop import store

    monkeypatch.setattr(laptop, "runner_enabled", lambda: enabled)
    monkeypatch.setattr(store, "org_installs", lambda user_id, org_id: [object()] * count)


def test_the_card_is_connected_once_the_org_has_a_laptop(monkeypatch):
    _laptops(monkeypatch, enabled=True, count=2)
    assert status._check_laptop("u1", "org-1") == {"connected": True, "laptops": 2}
    _laptops(monkeypatch, enabled=True, count=0)
    assert status._check_laptop("u1", "org-1") == {"connected": False, "laptops": 0}


def test_the_card_is_not_connected_with_the_runner_off_or_without_an_org(monkeypatch):
    _laptops(monkeypatch, enabled=False, count=2)
    assert status._check_laptop("u1", "org-1") == {"connected": False}
    _laptops(monkeypatch, enabled=True, count=2)
    assert status._check_laptop("u1", "") == {"connected": False}


# ---- a claim link opened by someone who is signed out ----


@pytest.fixture
def door(monkeypatch):
    """The three routes behind a claim link, with the account work replaced."""
    import flask

    calls = {"entered": [], "kept": [], "answer": "one-time-token", "first_user_of": None}
    caller = {"user_id": "placeholder"}

    def enter(code):
        calls["entered"].append(code)
        if isinstance(calls["answer"], Exception):
            raise calls["answer"]
        return calls["answer"]

    def keep(user_id, email, password, name=""):
        calls["kept"].append((user_id, email, password))
        if isinstance(calls["answer"], Exception):
            raise calls["answer"]
        return {"outcome": "kept", "org_id": "org-secret", "email": email}

    rbac_globals = routes.workspace.__globals__
    for name, value in {
        "get_user_id_from_request": lambda: caller["user_id"],
        "_audit_auth_failure": lambda *args, **kwargs: None,
        "request": flask.request,
        "jsonify": flask.jsonify,
    }.items():
        monkeypatch.setitem(rbac_globals, name, value)
    monkeypatch.setattr(routes, "request", flask.request)
    monkeypatch.setattr(routes, "jsonify", flask.jsonify)
    monkeypatch.setattr(routes, "anonymous_accounts_enabled", lambda: True)
    monkeypatch.setattr(routes.accounts, "enter", enter)
    monkeypatch.setattr(routes.accounts, "keep", keep)
    monkeypatch.setattr(routes.accounts, "unclaimed_of", lambda user_id: calls["first_user_of"])

    app = flask.Flask(__name__)
    app.add_url_rule("/api/laptops/enter", view_func=routes.laptop_enter, methods=["POST"])
    app.add_url_rule("/api/laptops/workspace", view_func=routes.workspace, methods=["GET"])
    app.add_url_rule("/api/laptops/keep", view_func=routes.keep_workspace, methods=["POST"])
    return type("Door", (), {"client": app.test_client(), "calls": calls, "caller": caller})


def test_a_link_is_exchanged_for_a_one_time_sign_in_and_nothing_else(door):
    response = door.client.post("/api/laptops/enter", json={"code": "the-code"})
    assert response.status_code == 200
    assert response.get_json() == {"handoff": "one-time-token"}
    assert door.calls["entered"] == ["the-code"]


def test_the_link_does_not_sign_anyone_in_where_the_cli_makes_no_accounts(door, monkeypatch):
    monkeypatch.setattr(routes, "anonymous_accounts_enabled", lambda: False)
    response = door.client.post("/api/laptops/enter", json={"code": "the-code"})
    assert response.status_code == 403 and response.get_json()["code"] == "SIGNUP_REQUIRED"
    assert door.calls["entered"] == []


@pytest.mark.parametrize("refusal,status", [
    (routes.accounts.ClaimError("This claim link is not valid.", 404), 404),
    (routes.accounts.ClaimError("This claim link has expired.", 410), 410),
    (RuntimeError("database is away, with a secret in the message"), 500),
])
def test_a_refused_link_says_why_and_a_failure_says_nothing_of_the_cause(door, refusal, status):
    door.calls["answer"] = refusal
    response = door.client.post("/api/laptops/enter", json={"code": "the-code"})
    assert response.status_code == status
    assert "handoff" not in response.get_json()
    assert "secret" not in response.get_json()["error"]


@pytest.mark.parametrize("body", [{}, {"code": ["a"]}, {"code": 7}, "not json"])
def test_a_body_with_no_code_is_passed_on_as_no_code(door, body):
    door.client.post("/api/laptops/enter", json=body)
    assert door.calls["entered"] == [""]


def test_each_link_has_its_own_request_limit(door):
    with door.client.application.test_request_context(json={"code": "one"}):
        first = routes._link_key()
    with door.client.application.test_request_context(json={"code": "two"}):
        second = routes._link_key()
    assert first != second and first.startswith("laptop-link:")
    # The code itself is not what is stored.
    assert "one" not in first


def test_the_notice_knows_whether_the_workspace_still_needs_an_email(door):
    assert door.client.get("/api/laptops/workspace").get_json() == {"unclaimed": False, "stopsAt": None}
    door.calls["first_user_of"] = {"org_id": "org-secret", "stops_at": "2026-12-05T00:00:00+00:00"}
    assert door.client.get("/api/laptops/workspace").get_json() == {
        "unclaimed": True, "stopsAt": "2026-12-05T00:00:00+00:00"}


def test_keeping_is_done_as_the_person_signed_in_and_never_as_someone_named_in_the_body(door):
    response = door.client.post("/api/laptops/keep", json={
        "email": "me@example.com", "password": "long enough", "user_id": "someone-else"})
    assert response.status_code == 200
    assert response.get_json() == {"outcome": "kept", "email": "me@example.com"}
    assert door.calls["kept"] == [("placeholder", "me@example.com", "long enough")]


def test_keeping_needs_a_session(door):
    door.caller["user_id"] = None
    assert door.client.post("/api/laptops/keep", json={"email": "me@example.com", "password": "long enough"}).status_code == 401
    assert door.client.get("/api/laptops/workspace").status_code == 401
    assert door.calls["kept"] == []


def test_a_refused_keep_says_why(door):
    door.calls["answer"] = routes.accounts.ClaimError("That email already has an Aurora account.", 409)
    response = door.client.post("/api/laptops/keep", json={"email": "me@example.com", "password": "long enough"})
    assert response.status_code == 409 and "already has" in response.get_json()["error"]
