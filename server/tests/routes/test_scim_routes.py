"""The SCIM endpoint an IdP calls (routes/scim/scim_routes.py).

These run the real routes and the real SQL against Postgres (skipped when it
is not reachable). Removal itself is ``services.member_removal``; here it is a
stand-in that deletes the user row, so the tests are about what SCIM asks for.
"""

import importlib
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from utils.auth import scim_tokens

ACME, OTHER = "org-acme", "org-other"
BASE = "https://aurora.example.com"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


@pytest.fixture
def db(db_session):
    with db_session.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE users (
                id VARCHAR(255) PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
                email VARCHAR(255) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL,
                name VARCHAR(255), role TEXT, org_id VARCHAR(255),
                email_verified BOOLEAN, must_change_password BOOLEAN,
                sso_subject TEXT, scim_user_name TEXT, scim_external_id TEXT,
                created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW()
            );
            CREATE UNIQUE INDEX ON users (org_id, LOWER(scim_user_name)) WHERE scim_user_name IS NOT NULL;
            CREATE TEMP TABLE org_sso_domains (
                org_id VARCHAR(255), domain VARCHAR(253), verified_at TIMESTAMP
            );
            CREATE TEMP TABLE org_sso_configs (org_id VARCHAR(255) PRIMARY KEY, default_role TEXT);
            CREATE TEMP TABLE org_scim_tokens (
                org_id VARCHAR(255) PRIMARY KEY, token_digest VARCHAR(80) NOT NULL UNIQUE,
                created_by VARCHAR(255), created_at TIMESTAMP DEFAULT NOW(), last_used_at TIMESTAMP
            );
            INSERT INTO org_sso_domains VALUES
                ('org-acme', 'example.com', NOW()), ('org-acme', 'pending.example', NULL),
                ('org-other', 'other.example', NOW());
            INSERT INTO org_sso_configs VALUES ('org-acme', 'editor');
            INSERT INTO users (id, email, password_hash, name, role, org_id) VALUES
                ('u-admin', 'admin@example.com', 'pw-admin', 'Ada Admin', 'admin', 'org-acme'),
                ('u-member', 'Member@example.com', 'pw-member', 'Mo Member', 'viewer', 'org-acme'),
                ('u-other', 'olga@other.example', 'pw-other', 'Olga Other', 'admin', 'org-other');
        """)
    db_session.commit()
    return db_session


@pytest.fixture
def scim(db, monkeypatch):
    """A client, the two orgs' tokens, and what the routes did besides SQL."""
    sys.modules.pop("routes.scim.scim_routes", None)
    routes = importlib.import_module("routes.scim.scim_routes")
    flask = importlib.import_module("flask")

    @contextmanager
    def _connection():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    def _remove(org_id, user_id):
        with db.cursor() as cur:
            cur.execute("SELECT role FROM users WHERE id = %s AND org_id = %s", (user_id, org_id))
            row = cur.fetchone()
            if not row:
                raise routes.MemberRemovalRefused("not_found")
            cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s AND role = 'admin' AND id <> %s",
                        (org_id, user_id))
            if row[0] == "admin" and cur.fetchone()[0] < 1:
                raise routes.MemberRemovalRefused(routes.LAST_ADMIN)
            cur.execute("DELETE FROM users WHERE id = %s AND org_id = %s", (user_id, org_id))
        db.commit()

    audits, roles = [], []
    monkeypatch.setattr(routes, "db_pool", SimpleNamespace(get_admin_connection=_connection))
    monkeypatch.setattr(routes, "remove_org_member", _remove)
    monkeypatch.setattr(routes, "_audit", lambda org, action, kind, rid, detail: audits.append((org, action, rid, detail)))
    monkeypatch.setattr(routes.sso, "public_backend_url", lambda: BASE)
    enforcer = importlib.import_module("utils.auth.enforcer")
    monkeypatch.setattr(enforcer, "assign_role_to_user", lambda *a: roles.append(a), raising=False)

    with db.cursor() as cur:
        tokens = {org: scim_tokens.issue_token(cur, org, None) for org in (ACME, OTHER)}
    db.commit()

    app = flask.Flask(__name__)
    app.register_blueprint(routes.scim_bp)
    return SimpleNamespace(client=app.test_client(), tokens=tokens, audits=audits, roles=roles, db=db)


def _auth(scim, org=ACME):
    return {"Authorization": "Bearer " + scim.tokens[org]}


def _user(db, user_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT email, name, role, org_id, password_hash, scim_user_name, scim_external_id "
            "FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    db.rollback()
    return row


def _count(db, org=ACME):
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s", (org,))
        count = cur.fetchone()[0]
    db.rollback()
    return count


def _entra_user(user_name="ada@example.com", **extra):
    return {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "externalId": "ada.l", "userName": user_name, "active": True,
        "displayName": "Ada Lovelace",
        "name": {"givenName": "Ada", "familyName": "Lovelace"},
        **extra,
    }


def _create(scim, **kwargs):
    return scim.client.post("/scim/v2/Users", json=_entra_user(**kwargs), headers=_auth(scim))


def _patch(scim, user_id, *operations, org=ACME):
    return scim.client.patch(f"/scim/v2/Users/{user_id}", headers=_auth(scim, org),
                             json={"schemas": [PATCH], "Operations": list(operations)})


# ---------------------------------------------------------------------------
# Who may call
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer aurora_scim_not-a-real-token"},
    {"Authorization": "Bearer "},
    {"Authorization": "Basic YWRtaW46YWRtaW4="},
    {"X-User-ID": "u-admin", "X-Org-ID": ACME},
], ids=["none", "unknown", "empty", "basic", "identity-headers"])
def test_a_request_without_the_orgs_token_is_refused(scim, headers):
    for method, path in (("get", "/scim/v2/Users"), ("get", "/scim/v2/Users/u-member"),
                         ("delete", "/scim/v2/Users/u-member")):
        resp = getattr(scim.client, method)(path, headers=headers)
        assert resp.status_code == 401
        assert resp.get_json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    assert _count(scim.db) == 2


def test_a_replaced_or_revoked_token_stops_working(scim):
    old = _auth(scim)
    with scim.db.cursor() as cur:
        new = scim_tokens.issue_token(cur, ACME, "u-admin")
    scim.db.commit()
    assert scim.client.get("/scim/v2/Users", headers=old).status_code == 401
    assert scim.client.get("/scim/v2/Users", headers={"Authorization": "Bearer " + new}).status_code == 200
    with scim.db.cursor() as cur:
        assert scim_tokens.revoke_token(cur, ACME) is True
        assert scim_tokens.scim_enabled(cur, ACME) is False
    scim.db.commit()
    assert scim.client.get("/scim/v2/Users", headers={"Authorization": "Bearer " + new}).status_code == 401


def test_only_the_digest_of_a_token_is_stored(scim):
    with scim.db.cursor() as cur:
        cur.execute("SELECT token_digest FROM org_scim_tokens WHERE org_id = %s", (ACME,))
        stored = cur.fetchone()[0]
    scim.db.rollback()
    assert stored.startswith("sha256:")
    assert scim.tokens[ACME] not in stored


def test_one_orgs_token_cannot_read_or_change_another_orgs_users(scim):
    other = _auth(scim, OTHER)
    listed = scim.client.get("/scim/v2/Users", headers=other).get_json()
    assert [u["id"] for u in listed["Resources"]] == ["u-other"]
    found = scim.client.get('/scim/v2/Users?filter=userName eq "admin@example.com"', headers=other).get_json()
    assert found["totalResults"] == 0
    assert scim.client.get("/scim/v2/Users/u-member", headers=other).status_code == 404
    resp = scim.client.delete("/scim/v2/Users/u-member", headers=other)
    assert resp.status_code == 404
    deactivate = {"op": "replace", "path": "active", "value": False}
    assert _patch(scim, "u-member", deactivate, org=OTHER).status_code == 404
    rename = {"op": "replace", "path": "displayName", "value": "Taken Over"}
    assert _patch(scim, "u-member", rename, org=OTHER).status_code == 404
    assert _user(scim.db, "u-member")[1] == "Mo Member"


def test_an_org_named_in_a_header_is_ignored(scim):
    headers = {**_auth(scim, OTHER), "X-Org-ID": ACME, "X-User-ID": "u-admin"}
    listed = scim.client.get("/scim/v2/Users", headers=headers).get_json()
    assert [u["id"] for u in listed["Resources"]] == ["u-other"]


# ---------------------------------------------------------------------------
# Looking users up
# ---------------------------------------------------------------------------

def test_entras_connection_test_gets_an_empty_list(scim):
    resp = scim.client.get('/scim/v2/Users?filter=userName eq "5f0d1c5e-nobody"', headers=_auth(scim))
    assert resp.status_code == 200
    assert resp.mimetype == "application/scim+json"
    assert resp.get_json() == {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": 0, "startIndex": 1, "itemsPerPage": 0, "Resources": [],
    }


def test_a_member_who_was_never_provisioned_is_found_by_email(scim):
    found = scim.client.get('/scim/v2/Users?filter=userName eq "member@EXAMPLE.com"', headers=_auth(scim)).get_json()
    assert [u["id"] for u in found["Resources"]] == ["u-member"]
    assert found["Resources"][0]["userName"] == "Member@example.com"


def test_listing_is_paged(scim):
    page = scim.client.get("/scim/v2/Users?startIndex=2&count=1", headers=_auth(scim)).get_json()
    assert (page["totalResults"], page["startIndex"], page["itemsPerPage"]) == (2, 2, 1)
    assert len(page["Resources"]) == 1


def test_a_filter_aurora_cannot_answer_is_refused(scim):
    resp = scim.client.get('/scim/v2/Users?filter=displayName co "a"', headers=_auth(scim))
    assert resp.status_code == 400
    assert resp.get_json()["scimType"] == "invalidFilter"


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------

def test_a_created_user_has_an_account_before_they_sign_in(scim):
    resp = _create(scim)
    assert resp.status_code == 201
    body = resp.get_json()
    assert resp.headers["Location"] == f"{BASE}/scim/v2/Users/{body['id']}"
    assert (body["userName"], body["externalId"], body["active"]) == ("ada@example.com", "ada.l", True)
    assert body["displayName"] == "Ada Lovelace"

    email, name, role, org_id, password_hash, user_name, external_id = _user(scim.db, body["id"])
    assert (email, name, org_id, user_name, external_id) == (
        "ada@example.com", "Ada Lovelace", ACME, "ada@example.com", "ada.l")
    # The org's default role, in both places a role lives.
    assert role == "editor"
    assert scim.roles == [(body["id"], "editor", ACME)]
    # A bcrypt hash of random bytes: nobody knows a password for it.
    assert password_hash.startswith("$2")
    assert (ACME, "register", body["id"], {}) in scim.audits

    for lookup in ('userName eq "ADA@example.com"', 'externalId eq "ada.l"'):
        found = scim.client.get(f"/scim/v2/Users?filter={lookup}", headers=_auth(scim)).get_json()
        assert [u["id"] for u in found["Resources"]] == [body["id"]]
    assert scim.client.get(f"/scim/v2/Users/{body['id']}", headers=_auth(scim)).get_json() == body


def test_the_work_email_is_the_account_email_when_the_user_name_differs(scim):
    # Entra's userName is the user principal name, which need not be the mailbox.
    resp = _create(scim, user_name="ada@corp.onmicrosoft.com",
                   emails=[{"type": "work", "primary": True, "value": "Ada.Lovelace@Example.com"}])
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["userName"] == "ada@corp.onmicrosoft.com"
    assert body["emails"][0]["value"] == "ada.lovelace@example.com"
    assert _user(scim.db, body["id"])[0] == "ada.lovelace@example.com"
    found = scim.client.get('/scim/v2/Users?filter=userName eq "ada@corp.onmicrosoft.com"',
                            headers=_auth(scim)).get_json()
    assert found["totalResults"] == 1


@pytest.mark.parametrize("user_name", ["eve@unverified.example", "eve@pending.example", "eve@other.example", "eve"])
def test_an_email_outside_the_orgs_verified_domains_is_refused(scim, user_name):
    resp = _create(scim, user_name=user_name)
    assert resp.status_code == 400
    assert resp.get_json()["scimType"] == "invalidValue"
    assert _count(scim.db) == 2


def test_an_email_that_belongs_to_another_org_is_never_moved(scim):
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_sso_domains VALUES ('org-acme', 'other.example', NOW())")
    scim.db.commit()
    resp = _create(scim, user_name="olga@other.example")
    assert resp.status_code == 409
    assert resp.get_json()["scimType"] == "uniqueness"
    assert _user(scim.db, "u-other")[3] == OTHER


def test_an_existing_member_is_adopted_not_duplicated(scim):
    resp = _create(scim, user_name="member@example.com")
    assert resp.status_code == 201
    assert resp.get_json()["id"] == "u-member"
    email, name, role, _, password_hash, user_name, external_id = _user(scim.db, "u-member")
    # Their role, password and name are theirs; only the IdP's identifiers are added.
    assert (email, name, role, password_hash) == ("Member@example.com", "Mo Member", "viewer", "pw-member")
    assert (user_name, external_id) == ("member@example.com", "ada.l")
    assert scim.roles == []
    assert _count(scim.db) == 2
    assert (ACME, "scim_user_linked", "u-member", {}) in scim.audits


def test_creating_the_same_user_twice_is_a_conflict(scim):
    assert _create(scim).status_code == 201
    again = _create(scim, emails=[{"type": "work", "value": "someone.else@example.com"}])
    assert again.status_code == 409
    assert _count(scim.db) == 3


def test_an_inactive_user_is_not_created(scim):
    resp = _create(scim, active=False)
    assert resp.status_code == 400
    assert _count(scim.db) == 2


@pytest.mark.parametrize("body", ["not json", "[]", "{}"])
def test_a_body_that_is_not_a_user_is_refused(scim, body):
    resp = scim.client.post("/scim/v2/Users", data=body, headers=_auth(scim),
                            content_type="application/scim+json")
    assert resp.status_code == 400


def test_an_oversized_body_is_refused(scim):
    resp = scim.client.post("/scim/v2/Users", data=b"{" + b" " * 70_000 + b"}", headers=_auth(scim),
                            content_type="application/scim+json")
    assert resp.status_code == 413


# ---------------------------------------------------------------------------
# Removing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("operation", [
    {"op": "Replace", "path": "active", "value": "False"},
    {"op": "replace", "path": "active", "value": False},
    {"op": "replace", "value": {"active": False}},
], ids=["entra", "compliant", "no-path"])
def test_deactivating_a_user_removes_the_account(scim, operation):
    resp = _patch(scim, "u-member", operation)
    assert resp.status_code == 200
    assert (resp.get_json()["id"], resp.get_json()["active"]) == ("u-member", False)
    assert _user(scim.db, "u-member") is None
    assert (ACME, "remove_member", ACME, {"target_user_id": "u-member"}) in scim.audits
    assert scim.client.get("/scim/v2/Users/u-member", headers=_auth(scim)).status_code == 404


def test_a_deactivation_sent_with_other_changes_still_removes(scim):
    resp = _patch(scim, "u-member",
                  {"op": "replace", "path": "displayName", "value": "Mo M."},
                  {"op": "replace", "path": "active", "value": "False"})
    assert resp.status_code == 200
    assert _user(scim.db, "u-member") is None


def test_delete_removes_the_account(scim):
    resp = scim.client.delete("/scim/v2/Users/u-member", headers=_auth(scim))
    assert resp.status_code == 204
    assert _user(scim.db, "u-member") is None
    resp = scim.client.delete("/scim/v2/Users/u-member", headers=_auth(scim))
    assert resp.status_code == 404


@pytest.mark.parametrize("how", ["patch", "delete"])
def test_the_last_admin_is_not_removed(scim, how):
    if how == "patch":
        resp = _patch(scim, "u-admin", {"op": "replace", "path": "active", "value": False})
    else:
        resp = scim.client.delete("/scim/v2/Users/u-admin", headers=_auth(scim))
    assert resp.status_code == 409
    assert _user(scim.db, "u-admin") is not None
    assert not [a for a in scim.audits if a[1] == "remove_member"]


# ---------------------------------------------------------------------------
# Changing
# ---------------------------------------------------------------------------

def test_activating_a_user_who_exists_changes_nothing(scim):
    resp = _patch(scim, "u-member", {"op": "replace", "path": "active", "value": "True"})
    assert resp.status_code == 200
    assert resp.get_json()["active"] is True
    assert scim.audits == []


def test_a_rename_in_the_idp_reaches_the_account(scim):
    created = _create(scim).get_json()
    resp = _patch(scim, created["id"],
                  {"op": "Replace", "path": "userName", "value": "ada.king@example.com"},
                  {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "Ada.King@example.com"},
                  {"op": "Replace", "path": "displayName", "value": "Ada King"},
                  {"op": "Add", "path": "title", "value": "Engineer"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert (body["userName"], body["displayName"]) == ("ada.king@example.com", "Ada King")
    email, name, role, *_ = _user(scim.db, created["id"])
    assert (email, name, role) == ("ada.king@example.com", "Ada King", "editor")
    assert scim.audits[-1] == (ACME, "scim_user_updated", created["id"],
                               {"fields": ["email", "name", "scim_user_name"]})


def test_the_email_follows_the_user_name_when_they_were_the_same(scim):
    created = _create(scim).get_json()
    resp = _patch(scim, created["id"], {"op": "Replace", "path": "userName", "value": "ada.king@example.com"})
    assert resp.status_code == 200
    assert _user(scim.db, created["id"])[0] == "ada.king@example.com"


def test_a_new_user_name_does_not_move_a_separate_email(scim):
    created = _create(scim, user_name="ada@corp.onmicrosoft.com",
                      emails=[{"type": "work", "value": "ada@example.com"}]).get_json()
    resp = _patch(scim, created["id"], {"op": "Replace", "path": "userName", "value": "ada2@corp.onmicrosoft.com"})
    assert resp.status_code == 200
    assert _user(scim.db, created["id"])[0] == "ada@example.com"


@pytest.mark.parametrize("email, status", [
    ("ada@unverified.example", 400),
    ("ADMIN@example.com", 409),
    ("not-an-email", 400),
])
def test_an_email_change_that_is_not_allowed_changes_nothing(scim, email, status):
    created = _create(scim).get_json()
    resp = _patch(scim, created["id"],
                  {"op": "Replace", "path": "displayName", "value": "Changed"},
                  {"op": "Replace", "path": 'emails[type eq "work"].value', "value": email})
    assert resp.status_code == status
    assert _user(scim.db, created["id"])[:2] == ("ada@example.com", "Ada Lovelace")


def test_patching_a_user_who_is_gone_is_not_found(scim):
    resp = _patch(scim, "no-such-user", {"op": "replace", "path": "active", "value": True})
    assert resp.status_code == 404


def test_a_scim_token_route_does_not_exist_for_groups(scim):
    assert scim.client.get("/scim/v2/Groups", headers=_auth(scim)).status_code == 404
