"""Who can see, revoke and use an MCP token.

A token acts as the member who created it. These tests run the real routes
and the real SQL against Postgres (skipped when it is not reachable) with a
real Casbin enforcer when Casbin is installed (the shipped default policies
either way).
"""

import importlib
import os
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import casbin
import pytest

os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from utils.auth import enforcer as enforcer_module

ORG = "org-1"
OTHER_ORG = "org-2"
ADMIN, EDITOR, EDITOR_2, VIEWER, OUTSIDER = "u-admin", "u-editor", "u-editor-2", "u-viewer", "u-outsider"
CAP = {"X-Aurora-Access-Cap": "read_only"}


@pytest.fixture
def web():
    """Flask and the modules under test, imported together.

    Other test files drop ``flask`` from ``sys.modules``; a route module kept
    from an earlier import would then hold a ``request`` proxy that this
    test's app never binds.
    """
    for name in [m for m in sys.modules if m in ("routes.mcp_token_routes", "utils.auth.rbac_decorators")]:
        del sys.modules[name]
    return SimpleNamespace(
        flask=importlib.import_module("flask"),
        rbac=importlib.import_module("utils.auth.rbac_decorators"),
        tokens=importlib.import_module("routes.mcp_token_routes"),
    )


class _PolicyTable:
    """The shipped default policies and role hierarchy, for a test env that
    does not install Casbin. Answers ``enforce`` the way the shipped model does:
    a subject holds a permission directly or through a role it is linked to."""

    def __init__(self):
        self._links = set()

    def add_policy(self, *_policy):
        """Policies are read from the shipped defaults."""

    def add_grouping_policy(self, subject, role, domain):
        self._links.add((subject, role, domain))

    def _roles(self, subject, domain):
        held, frontier = {subject}, [subject]
        while frontier:
            current = frontier.pop()
            for child, parent, link_domain in self._links:
                if child == current and link_domain in (domain, "*") and parent not in held:
                    held.add(parent)
                    frontier.append(parent)
        return held

    def enforce(self, subject, domain, resource, action):
        held = self._roles(subject, domain)
        return any(
            role in held and policy_domain in (domain, "*")
            and (obj, act) == (resource, action)
            for role, policy_domain, obj, act in enforcer_module._DEFAULT_POLICIES
        )


def _shipped_enforcer():
    if not hasattr(casbin, "__file__"):  # stubbed by conftest: not installed
        return _PolicyTable()
    enforcer = casbin.Enforcer(enforcer_module._model_path())
    enforcer.add_named_domain_matching_func("g", lambda k1, k2: k1 == k2 or k2 == "*")
    return enforcer


@pytest.fixture
def roles(monkeypatch):
    """The shipped RBAC model and default policies, held in memory."""
    enforcer = _shipped_enforcer()
    for policy in enforcer_module._DEFAULT_POLICIES:
        enforcer.add_policy(*policy)
    for link in enforcer_module._DEFAULT_ROLE_HIERARCHY:
        enforcer.add_grouping_policy(*link)
    enforcer.add_grouping_policy(ADMIN, "admin", ORG)
    enforcer.add_grouping_policy(EDITOR, "editor", ORG)
    enforcer.add_grouping_policy(EDITOR_2, "editor", ORG)
    enforcer.add_grouping_policy(VIEWER, "viewer", ORG)
    enforcer.add_grouping_policy(OUTSIDER, "admin", OTHER_ORG)
    monkeypatch.setattr(enforcer_module, "get_enforcer", lambda: enforcer)
    monkeypatch.setattr(enforcer_module, "reload_if_stale", lambda: None)
    return enforcer


@pytest.fixture
def db(db_session):
    """Session-local stand-ins for the two tables the routes touch."""
    with db_session.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE users (
                id VARCHAR(255) PRIMARY KEY, email TEXT, name TEXT,
                org_id VARCHAR(255), role TEXT
            );
            CREATE TEMP TABLE mcp_tokens (
                id SERIAL PRIMARY KEY, token VARCHAR(128) UNIQUE NOT NULL,
                user_id TEXT NOT NULL, org_id VARCHAR(255), name TEXT,
                created_at TIMESTAMP DEFAULT NOW(), last_used_at TIMESTAMP,
                expires_at TIMESTAMP,
                status TEXT DEFAULT 'active',
                access TEXT NOT NULL DEFAULT 'full',
                note TEXT, issued_by TEXT
            );
            CREATE TEMP TABLE mcp_token_calls (
                id BIGSERIAL PRIMARY KEY, token_id INTEGER NOT NULL REFERENCES mcp_tokens(id),
                org_id VARCHAR(255) NOT NULL, user_id TEXT NOT NULL, tool TEXT NOT NULL,
                outcome TEXT NOT NULL, duration_ms INTEGER,
                called_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.executemany(
            "INSERT INTO users (id, email, name, org_id, role) VALUES (%s, %s, %s, %s, %s)",
            [
                (ADMIN, "admin@example.com", "Ada", ORG, "admin"),
                (EDITOR, "editor@example.com", "Ed", ORG, "editor"),
                (EDITOR_2, "editor2@example.com", "Eve", ORG, "editor"),
                (VIEWER, "viewer@example.com", "Vic", ORG, "viewer"),
                (OUTSIDER, "out@example.com", "Oz", OTHER_ORG, "admin"),
            ],
        )
    db_session.commit()
    return db_session


@pytest.fixture
def client(db, roles, web, monkeypatch):
    token_routes, rbac_module = web.tokens, web.rbac

    @contextmanager
    def _connection():
        yield db

    monkeypatch.setattr(token_routes, "connect_to_db_as_user", _connection)
    monkeypatch.setattr(token_routes, "set_rls_context", lambda *a, **k: None)
    monkeypatch.setattr(token_routes, "record_audit_event", lambda *a, **k: None)
    monkeypatch.setattr(rbac_module, "_audit_auth_failure", lambda *a, **k: None)
    for module in (token_routes, rbac_module):
        monkeypatch.setattr(
            module, "get_org_id_from_request",
            lambda: web.flask.request.headers.get("X-Org-ID"),
        )
    app = web.flask.Flask(__name__)
    app.register_blueprint(token_routes.mcp_token_bp)
    return app.test_client()


def _as(user_id, org_id=ORG, **extra):
    return {"X-User-ID": user_id, "X-Org-ID": org_id, **extra}


def _create(client, user_id, name="t", **body):
    body = {"name": name, "note": "for the tests", **body}
    resp = client.post("/api/mcp/tokens", json=body, headers=_as(user_id))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _held(db, user_id, name, access="full"):
    """A token the member already holds: made before creation was admin-only,
    or inserted directly on a self-hosted install."""
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO mcp_tokens (token, user_id, org_id, name, access) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (f"sha256:{user_id}:{name}", user_id, ORG, name, access),
        )
        token_id = cur.fetchone()[0]
    db.commit()
    return token_id


def _status(db, token_id):
    with db.cursor() as cur:
        cur.execute("SELECT status FROM mcp_tokens WHERE id = %s", (token_id,))
        return cur.fetchone()[0]


def _secret(db, token_id):
    with db.cursor() as cur:
        cur.execute("SELECT token FROM mcp_tokens WHERE id = %s", (token_id,))
        return cur.fetchone()[0]


def _listed(client, user_id, token_id):
    """The token as the org-wide list shows it to an admin, or its owner's list to them."""
    path = "/api/mcp/tokens/org" if user_id == ADMIN else "/api/mcp/tokens"
    return next(t for t in client.get(path, headers=_as(user_id)).get_json()["tokens"] if t["id"] == token_id)


def _set_role(db, user_id, role):
    with db.cursor() as cur:
        cur.execute("UPDATE users SET role = %s WHERE id = %s", (role, user_id))
    db.commit()


def test_admin_sees_every_token_in_the_org_with_its_owner(client, db):
    created = _create(client, ADMIN, "admin laptop", access="read_only", expires_days=None)
    _held(db, EDITOR, "editor cursor")

    resp = client.get("/api/mcp/tokens/org", headers=_as(ADMIN))

    assert resp.status_code == 200
    by_name = {t["name"]: t for t in resp.get_json()["tokens"]}
    assert set(by_name) == {"admin laptop", "editor cursor"}
    theirs = by_name["editor cursor"]
    assert theirs["owner_email"] == "editor@example.com"
    assert theirs["owner_role"] == "editor"
    assert theirs["access"] == "full"
    assert theirs["is_mine"] is False
    assert by_name["admin laptop"]["is_mine"] is True
    assert by_name["admin laptop"]["access"] == "read_only"
    from utils.auth.service_tokens import token_digest
    with db.cursor() as cur:
        # Created with a null lifetime, so it does not expire.
        cur.execute("SELECT token = %s, expires_at IS NULL FROM mcp_tokens WHERE id = %s",
                    (token_digest(created["token"]), created["id"]))
        assert cur.fetchone() == (True, True)
    # The secret is shown once, at creation, to its owner only.
    assert created["token"] not in resp.get_data(as_text=True)


def test_a_non_admin_cannot_list_other_members_tokens(client, db):
    _create(client, ADMIN, "admin laptop")
    _held(db, EDITOR, "mine")

    assert client.get("/api/mcp/tokens/org", headers=_as(EDITOR)).status_code == 403
    assert client.get("/api/mcp/tokens/org", headers=_as(VIEWER)).status_code == 403

    own = client.get("/api/mcp/tokens", headers=_as(EDITOR)).get_json()["tokens"]
    assert [t["name"] for t in own] == ["mine"]


def test_an_admin_of_another_org_sees_and_revokes_nothing_here(client, db):
    token_id = _held(db, EDITOR, "editor cursor")

    listed = client.get("/api/mcp/tokens/org", headers=_as(OUTSIDER, OTHER_ORG))
    assert listed.get_json()["tokens"] == []
    revoked = client.delete(f"/api/mcp/tokens/org/{token_id}", headers=_as(OUTSIDER, OTHER_ORG))

    assert revoked.status_code == 404
    assert _status(db, token_id) == "active"


def test_admin_can_revoke_another_members_token(client, db):
    token_id = _held(db, EDITOR, "editor cursor")

    resp = client.delete(f"/api/mcp/tokens/org/{token_id}", headers=_as(ADMIN))

    assert resp.status_code == 200
    assert _status(db, token_id) == "revoked"


def test_an_editor_cannot_revoke_another_members_token(client, db):
    token_id = _held(db, EDITOR, "editor cursor")

    as_owner = client.delete(f"/api/mcp/tokens/{token_id}", headers=_as(EDITOR_2))
    as_admin = client.delete(f"/api/mcp/tokens/org/{token_id}", headers=_as(EDITOR_2))

    assert (as_owner.status_code, as_admin.status_code) == (404, 403)
    assert _status(db, token_id) == "active"


def test_a_token_past_its_expiry_is_listed_as_expired(client, db):
    token_id = _held(db, EDITOR, "old")
    with db.cursor() as cur:
        cur.execute("UPDATE mcp_tokens SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (token_id,))
    db.commit()

    tokens = client.get("/api/mcp/tokens", headers=_as(EDITOR)).get_json()["tokens"]

    assert tokens[0]["status"] == "expired"


def test_an_unknown_access_level_is_refused(client):
    resp = client.post("/api/mcp/tokens", json={"name": "t", "note": "n", "access": "admin"}, headers=_as(ADMIN))

    assert resp.status_code == 400
    assert "access" in resp.get_json()["error"]


def test_a_token_carries_its_note_and_lifetime(client, db):
    created = _create(client, ADMIN, "admin laptop", note="  Cursor, incident reads  ", expires_days=90)

    listed = client.get("/api/mcp/tokens", headers=_as(ADMIN)).get_json()["tokens"]

    assert listed[0]["note"] == created["note"] == "Cursor, incident reads"
    with db.cursor() as cur:
        cur.execute("SELECT expires_at - NOW() FROM mcp_tokens WHERE id = %s", (created["id"],))
        left = cur.fetchone()[0]
    assert 89 <= left.days <= 90


def _expires_in_days(db, token_id):
    with db.cursor() as cur:
        cur.execute("SELECT expires_at, expires_at - NOW() FROM mcp_tokens WHERE id = %s", (token_id,))
        expires_at, left = cur.fetchone()
    return None if expires_at is None else left.days


def test_a_token_sent_without_a_lifetime_gets_the_default_of_90_days(client, db):
    assert _expires_in_days(db, _create(client, ADMIN)["id"]) in (89, 90)


def test_a_token_sent_with_a_null_lifetime_never_expires(client, db):
    assert _expires_in_days(db, _create(client, ADMIN, expires_days=None)["id"]) is None


def test_a_token_can_stop_working_on_a_chosen_day(client, db):
    created = _create(client, ADMIN, expires_at="2099-03-31T23:59:59+02:00")

    assert created["expires_at"].startswith("2099-03-31T21:59:59")


@pytest.mark.parametrize("body, message", [
    ({"expires_at": "2001-01-01T00:00:00Z"}, "in the future"),
    ({"expires_at": "2099-01-01T00:00:00"}, "time zone"),
    ({"expires_at": "next tuesday"}, "date and time"),
    ({"expires_at": "2099-01-01T00:00:00Z", "expires_days": 30}, "not both"),
    ({"expires_days": 0}, "positive integer"),
])
def test_a_bad_expiry_is_refused(client, db, body, message):
    resp = client.post("/api/mcp/tokens", json={"name": "t", "note": "n", **body}, headers=_as(ADMIN))

    assert resp.status_code == 400
    assert message in resp.get_json()["error"]


def test_an_admin_makes_a_token_that_acts_as_a_member(client, db):
    created = _create(client, ADMIN, "Ed's Cursor", for_user_id=EDITOR)

    with db.cursor() as cur:
        cur.execute("SELECT user_id FROM mcp_tokens WHERE id = %s", (created["id"],))
        assert cur.fetchone()[0] == EDITOR
    editors = client.get("/api/mcp/tokens", headers=_as(EDITOR)).get_json()["tokens"]
    admins = client.get("/api/mcp/tokens", headers=_as(ADMIN)).get_json()["tokens"]
    assert [t["name"] for t in editors] == ["Ed's Cursor"]
    assert (editors[0]["issued"], editors[0]["issued_by"], editors[0]["issued_by_me"]) == (True, "Ada", False)
    assert admins == []
    everyone = client.get("/api/mcp/tokens/org", headers=_as(ADMIN)).get_json()["tokens"]
    assert everyone[0]["issued_by_me"] is True
    revoked = client.delete(f"/api/mcp/tokens/{created['id']}", headers=_as(EDITOR))
    assert revoked.status_code == 200


def test_the_audit_entry_names_the_admin_and_the_member(client, db, web, monkeypatch):
    events = []
    monkeypatch.setattr(web.tokens, "record_audit_event", lambda *a, **k: events.append(a))

    _create(client, ADMIN, for_user_id=EDITOR)

    org_id, actor, action, _type, _id, detail = events[0][:6]
    assert (actor, action, detail["for_user_id"]) == (ADMIN, "create_mcp_token", EDITOR)


@pytest.mark.parametrize("for_user_id, message", [
    (OUTSIDER, "not a member"),
    ("u-nobody", "not a member"),
    (42, "member id"),
])
def test_a_token_for_someone_outside_the_org_is_refused(client, db, for_user_id, message):
    resp = client.post("/api/mcp/tokens", json={"name": "t", "note": "n", "for_user_id": for_user_id},
                       headers=_as(ADMIN))

    assert resp.status_code == 400
    assert message in resp.get_json()["error"]


def test_a_token_for_another_admin_is_refused(client, db):
    with db.cursor() as cur:
        cur.execute("INSERT INTO users VALUES ('u-admin-2', 'a2@example.com', 'Al', %s, 'admin')", (ORG,))
    db.commit()

    resp = client.post("/api/mcp/tokens", json={"name": "t", "note": "n", "for_user_id": "u-admin-2"},
                       headers=_as(ADMIN))

    assert resp.status_code == 400
    assert "Another admin" in resp.get_json()["error"]


@pytest.mark.parametrize("note", [None, "", "   ", 42, "x" * 501])
def test_a_token_without_a_usable_note_is_refused(client, db, note):
    resp = client.post("/api/mcp/tokens", json={"name": "t", "note": note}, headers=_as(ADMIN))

    assert resp.status_code == 400
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM mcp_tokens")
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("member", [EDITOR, VIEWER])
def test_only_an_admin_can_generate_a_token(client, db, member):
    resp = client.post("/api/mcp/tokens", json={"name": "t"}, headers=_as(member))

    assert resp.status_code == 403
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM mcp_tokens")
        assert cur.fetchone()[0] == 0


def test_a_member_still_lists_and_revokes_a_token_they_hold(client, db):
    token_id = _held(db, EDITOR, "editor cursor")

    listed = client.get("/api/mcp/tokens", headers=_as(EDITOR)).get_json()["tokens"]
    revoked = client.delete(f"/api/mcp/tokens/{token_id}", headers=_as(EDITOR))

    assert [t["name"] for t in listed] == ["editor cursor"]
    assert revoked.status_code == 200
    assert _status(db, token_id) == "revoked"


def test_a_read_only_token_cannot_mint_or_revoke_tokens(client, db):
    """The MCP proxy marks a read-only token's calls; they act as a viewer."""
    token_id = _create(client, ADMIN, "admin laptop")["id"]

    secret = _secret(db, token_id)
    calls = [
        client.post("/api/mcp/tokens", json={"name": "escalate"}, headers=_as(ADMIN, **CAP)),
        client.delete(f"/api/mcp/tokens/{token_id}", headers=_as(ADMIN, **CAP)),
        client.delete(f"/api/mcp/tokens/org/{token_id}", headers=_as(ADMIN, **CAP)),
        client.get("/api/mcp/tokens/org", headers=_as(ADMIN, **CAP)),
        # A new secret for its owner's full-access token would give it their whole role.
        client.post(f"/api/mcp/tokens/{token_id}/rotate", headers=_as(ADMIN, **CAP)),
        client.post(f"/api/mcp/tokens/org/{token_id}/rotate", headers=_as(ADMIN, **CAP)),
        client.patch(f"/api/mcp/tokens/org/{token_id}", json={"expires_days": None}, headers=_as(ADMIN, **CAP)),
    ]

    assert [c.status_code for c in calls] == [403] * len(calls)
    assert (_status(db, token_id), _secret(db, token_id)) == ("active", secret)


# ---------------------------------------------------------------------------
# Rotating a token and changing its expiry
# ---------------------------------------------------------------------------


def _rotate(client, user_id, token_id, org=False):
    path = f"/api/mcp/tokens/{'org/' if org else ''}{token_id}/rotate"
    return client.post(path, headers=_as(user_id))


def test_a_member_rotates_their_own_token_and_only_the_new_secret_works(client, db):
    created = _create(client, ADMIN, "Ed's Cursor", for_user_id=EDITOR, expires_days=30)
    old_secret = _secret(db, created["id"])

    resp = _rotate(client, EDITOR, created["id"])

    body = resp.get_json()
    assert resp.status_code == 200
    assert body["token"].startswith("aurora_mcp_")
    assert body["token"] != created["token"]
    # Same token, new secret; rotating does not extend it.
    assert _secret(db, created["id"]) not in (old_secret, body["token"])
    assert body["expires_at"] == created["expires_at"]
    listed = _listed(client, EDITOR, created["id"])
    assert (listed["name"], listed["note"], listed["status"]) == ("Ed's Cursor", "for the tests", "active")
    # Only Ed has the secret now, so the admin is no longer named as holding it.
    assert (listed["issued"], listed["issued_by"]) == (False, None)


def test_an_admin_rotates_a_members_token_and_holds_the_new_secret(client, db):
    token_id = _held(db, EDITOR, "editor cursor")

    resp = _rotate(client, ADMIN, token_id, org=True)

    assert resp.status_code == 200
    assert _listed(client, ADMIN, token_id)["issued_by_me"] is True


def test_rotating_is_refused_where_it_would_hand_over_someone_elses_secret(client, db):
    with db.cursor() as cur:
        cur.execute("INSERT INTO users VALUES ('u-admin-2', 'a2@example.com', 'Al', %s, 'admin')", (ORG,))
    db.commit()
    other_admins = _held(db, "u-admin-2", "al laptop")
    editors = _held(db, EDITOR, "editor cursor")

    responses = [
        _rotate(client, ADMIN, other_admins, org=True),  # one admin does not hold another's
        _rotate(client, EDITOR_2, editors),  # a member rotates only their own
        _rotate(client, OUTSIDER, editors, org=True),  # nor does another org's admin
    ]

    assert [r.status_code for r in responses] == [404, 404, 403]
    assert _secret(db, other_admins) == "sha256:u-admin-2:al laptop"
    assert _secret(db, editors) == f"sha256:{EDITOR}:editor cursor"


@pytest.mark.parametrize("state_sql", [
    "status = 'revoked'",
    "expires_at = NOW() - INTERVAL '1 day'",
])
def test_a_revoked_or_expired_token_is_not_rotated(client, db, state_sql):
    token_id = _held(db, EDITOR, "editor cursor")
    with db.cursor() as cur:
        cur.execute(f"UPDATE mcp_tokens SET {state_sql} WHERE id = %s", (token_id,))
    db.commit()

    assert _rotate(client, EDITOR, token_id).status_code == 404
    assert _rotate(client, ADMIN, token_id, org=True).status_code == 404


def test_a_viewer_revokes_and_rotates_the_token_an_admin_made_them(client, db):
    created = _create(client, ADMIN, for_user_id=VIEWER)

    rotated = _rotate(client, VIEWER, created["id"])
    revoked = client.delete(f"/api/mcp/tokens/{created['id']}", headers=_as(VIEWER))

    assert (rotated.status_code, revoked.status_code) == (200, 200)
    assert _status(db, created["id"]) == "revoked"


@pytest.mark.parametrize("change", [
    lambda db: _set_role(db, ADMIN, "editor"),  # the admin who holds the secret lost the role
    lambda db: _set_role(db, EDITOR, "admin"),  # its owner is an admin now
])
def test_a_token_held_by_an_admin_pauses_when_roles_change_until_its_owner_rotates_it(client, db, change):
    created = _create(client, ADMIN, for_user_id=EDITOR)

    change(db)

    assert _listed(client, EDITOR, created["id"])["status"] == "paused"
    assert _rotate(client, EDITOR, created["id"]).status_code == 200
    assert _listed(client, EDITOR, created["id"])["status"] == "active"


def _change_expiry(client, token_id, user_id=ADMIN, **body):
    return client.patch(f"/api/mcp/tokens/org/{token_id}", json=body, headers=_as(user_id))


def test_an_admin_extends_an_expired_token_and_it_works_again_with_the_same_secret(client, db):
    token_id = _held(db, EDITOR, "editor cursor")
    with db.cursor() as cur:
        cur.execute("UPDATE mcp_tokens SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (token_id,))
    db.commit()

    resp = _change_expiry(client, token_id, expires_days=30)

    assert resp.status_code == 200
    assert _listed(client, ADMIN, token_id)["status"] == "active"
    assert _expires_in_days(db, token_id) in (29, 30)
    assert _secret(db, token_id) == f"sha256:{EDITOR}:editor cursor"


@pytest.mark.parametrize("body, days", [
    ({"expires_days": None}, None),
    ({"expires_at": "2099-03-31T23:59:59Z"}, "far"),
])
def test_an_admin_sets_a_token_to_never_expire_or_to_a_chosen_day(client, db, body, days):
    token_id = _create(client, ADMIN, expires_days=30)["id"]

    assert _change_expiry(client, token_id, **body).status_code == 200
    left = _expires_in_days(db, token_id)
    assert left is None if days is None else left > 365


def test_an_expiry_change_is_audited_with_the_old_and_new_dates(client, db, web, monkeypatch):
    token_id = _create(client, ADMIN, expires_days=30)["id"]
    events = []
    monkeypatch.setattr(web.tokens, "record_audit_event", lambda *a, **k: events.append(a))

    _change_expiry(client, token_id, expires_days=None)
    _rotate(client, ADMIN, token_id)

    changed, rotated = events
    actor, action, detail = changed[1], changed[2], changed[5]
    assert (actor, action, detail["new_expires_at"]) == (ADMIN, "change_mcp_token_expiry", None)
    assert detail["old_expires_at"] is not None
    assert rotated[1:3] == (ADMIN, "rotate_mcp_token")


@pytest.mark.parametrize("body, code", [
    ({}, 400),  # nothing to change to
    ({"expires_at": "2001-01-01T00:00:00Z"}, 400),
    ({"expires_days": 0}, 400),
])
def test_a_bad_expiry_change_is_refused(client, db, body, code):
    token_id = _create(client, ADMIN, expires_days=30)["id"]

    assert _change_expiry(client, token_id, **body).status_code == code
    assert _expires_in_days(db, token_id) in (29, 30)


def test_a_revoked_token_keeps_its_expiry_and_stays_revoked(client, db):
    token_id = _create(client, ADMIN, expires_days=30)["id"]
    client.delete(f"/api/mcp/tokens/{token_id}", headers=_as(ADMIN))

    assert _change_expiry(client, token_id, expires_days=None).status_code == 404
    assert _status(db, token_id) == "revoked"


@pytest.mark.parametrize("member", [EDITOR, VIEWER])
def test_only_an_admin_changes_an_expiry(client, db, member):
    token_id = _held(db, member, "theirs")

    assert _change_expiry(client, token_id, member, expires_days=None).status_code == 403


def test_an_admin_of_another_org_cannot_change_an_expiry_here(client, db):
    token_id = _create(client, ADMIN, expires_days=30)["id"]

    assert _change_expiry(client, token_id, OUTSIDER, expires_days=None).status_code == 403


def test_a_member_leaving_the_org_leaves_their_tokens_behind_revoked(client, db):
    """A token and its history stay in the org it was made in; a transfer does
    not move it (org_backfill) and does not delete it, so its calls stay too."""
    from utils.auth.service_tokens import revoke_member_mcp_tokens
    from utils.db.org_backfill import _USER_SCOPED_TABLES_SQL

    mine, eds = _create(client, ADMIN)["id"], _held(db, EDITOR, "editor cursor")
    with db.cursor() as cur:
        revoke_member_mcp_tokens(cur, EDITOR, ORG)
    db.commit()

    assert (_status(db, mine), _status(db, eds)) == ("active", "revoked")
    assert "'mcp_tokens', 'mcp_token_calls')" in _USER_SCOPED_TABLES_SQL


def _called(db, token_id, user_id, tool, outcome="ok", days_ago=0, org_id=ORG):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO mcp_token_calls (token_id, org_id, user_id, tool, outcome, duration_ms, called_at) "
            "VALUES (%s, %s, %s, %s, %s, 12, NOW() - make_interval(days => %s))",
            (token_id, org_id, user_id, tool, outcome, days_ago),
        )
    db.commit()


def _activity(client, user_id=ADMIN, org_id=ORG, **params):
    return client.get("/api/mcp/tokens/activity", query_string=params, headers=_as(user_id, org_id))


def test_admin_sees_what_each_token_ran(client, db):
    mine = _create(client, ADMIN, "admin laptop")["id"]
    theirs = _held(db, EDITOR, "editor cursor")
    _called(db, theirs, EDITOR, "list_incidents")
    _called(db, theirs, EDITOR, "call_tool:terraform_apply", "refused")
    _called(db, theirs, EDITOR, "get_incident", "error")
    _called(db, theirs, EDITOR, "list_incidents", days_ago=40)

    resp = _activity(client, period="30d")

    assert resp.status_code == 200
    body = resp.get_json()
    by_id = {t["id"]: t for t in body["tokens"]}
    assert (by_id[theirs]["calls"], by_id[theirs]["errors"], by_id[theirs]["refused"]) == (3, 1, 1)
    assert by_id[theirs]["owner_email"] == "editor@example.com"
    assert by_id[mine]["calls"] == 0
    assert by_id[mine]["note"] == "for the tests"
    assert [t["id"] for t in body["tokens"]][0] == theirs
    assert [c["tool"] for c in body["calls"]] == ["get_incident", "call_tool:terraform_apply", "list_incidents"]
    assert body["calls"][0]["token_name"] == "editor cursor"

    ninety = _activity(client, period="90d").get_json()
    assert {t["id"]: t["calls"] for t in ninety["tokens"]}[theirs] == 4


def test_activity_can_be_narrowed_to_one_token(client, db):
    a = _held(db, EDITOR, "a")
    b = _held(db, EDITOR_2, "b")
    _called(db, a, EDITOR, "list_incidents")
    _called(db, b, EDITOR_2, "get_incident")

    calls = _activity(client, token_id=str(b)).get_json()["calls"]

    assert [c["tool"] for c in calls] == ["get_incident"]


def test_a_revoked_token_is_listed_only_while_it_has_calls_in_the_period(client, db):
    used = _held(db, EDITOR, "used then revoked")
    _held(db, EDITOR, "revoked unused")
    _called(db, used, EDITOR, "list_incidents")
    with db.cursor() as cur:
        cur.execute("UPDATE mcp_tokens SET status = 'revoked'")
    db.commit()

    names = [t["name"] for t in _activity(client).get_json()["tokens"]]

    assert names == ["used then revoked"]


def test_activity_goes_back_a_year_or_all_the_way(client, db):
    token = _held(db, EDITOR, "old hand")
    _called(db, token, EDITOR, "list_incidents", days_ago=200)
    _called(db, token, EDITOR, "list_incidents", days_ago=800)

    def calls(period):
        return {t["id"]: t["calls"] for t in _activity(client, period=period).get_json()["tokens"]}[token]

    assert (calls("1y"), calls("all")) == (1, 2)


def test_activity_can_be_narrowed_to_one_outcome(client, db):
    token = _held(db, EDITOR, "e")
    _called(db, token, EDITOR, "get_incident", "error")
    for _ in range(3):
        _called(db, token, EDITOR, "list_incidents")

    calls = _activity(client, outcome="error").get_json()["calls"]

    assert [(c["tool"], c["outcome"]) for c in calls] == [("get_incident", "error")]


def test_a_limit_hit_is_counted_apart_from_calls(client, db):
    token = _held(db, EDITOR, "busy")
    _called(db, token, EDITOR, "list_incidents")
    _called(db, token, EDITOR, "list_incidents", "limited")

    row = _activity(client).get_json()["tokens"][0]

    assert (row["calls"], row["limited"]) == (1, 1)


def test_activity_stays_in_its_org(client, db):
    here = _held(db, EDITOR, "here")
    _called(db, here, EDITOR, "list_incidents")

    body = _activity(client, OUTSIDER, OTHER_ORG).get_json()

    assert (body["tokens"], body["calls"]) == ([], [])


@pytest.mark.parametrize("member", [EDITOR, VIEWER])
def test_only_an_admin_sees_token_activity(client, member):
    assert _activity(client, member).status_code == 403


@pytest.mark.parametrize("params", [
    {"period": "2y"}, {"outcome": "fine"}, {"token_id": "1 OR 1=1"}, {"token_id": "²"}, {"token_id": "2147483648"},
])
def test_a_bad_activity_filter_is_refused(client, params):
    assert _activity(client, **params).status_code == 400


def test_the_largest_token_id_is_a_valid_filter(client):
    assert _activity(client, token_id="2147483647").status_code == 200


def test_a_read_only_token_cannot_read_token_activity(client):
    assert client.get("/api/mcp/tokens/activity", headers=_as(ADMIN, **CAP)).status_code == 403


# ---------------------------------------------------------------------------
# The read-only cap itself (no database needed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user_id", [ADMIN, EDITOR])
def test_a_read_only_call_reads_but_does_not_write(roles, web, user_id):
    with web.flask.Flask(__name__).test_request_context(headers=CAP):
        assert enforcer_module.enforce_with_reload(user_id, ORG, "incidents", "read") is True
        assert enforcer_module.enforce_with_reload(user_id, ORG, "incidents", "write") is False
        assert enforcer_module.enforce_with_reload(user_id, ORG, "actions", "write") is False


def test_a_read_only_call_loses_admin_rights(roles, web):
    with web.flask.Flask(__name__).test_request_context(headers=CAP):
        assert enforcer_module.enforce_with_reload(ADMIN, ORG, "users", "manage") is False
        assert enforcer_module.enforce_with_reload(ADMIN, ORG, "llm_config", "read") is False


def test_the_cap_never_grants_what_the_caller_lacks(roles, web):
    with web.flask.Flask(__name__).test_request_context(headers=CAP):
        assert enforcer_module.enforce_with_reload("u-nobody", ORG, "incidents", "read") is False
        assert enforcer_module.enforce_with_reload(OUTSIDER, ORG, "incidents", "read") is False


def test_calls_without_the_cap_keep_the_callers_role(roles, web):
    with web.flask.Flask(__name__).test_request_context():
        assert enforcer_module.enforce_with_reload(EDITOR, ORG, "incidents", "write") is True
        assert enforcer_module.enforce_with_reload(ADMIN, ORG, "users", "manage") is True
    # Background work has no request and is not capped.
    assert enforcer_module.enforce_with_reload(EDITOR, ORG, "incidents", "write") is True
