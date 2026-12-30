"""The SCIM endpoint an IdP calls (routes/scim/scim_routes.py).

These run the real routes and the real SQL against Postgres (skipped when it
is not reachable). Removal itself is ``services.member_removal``; here it is a
stand-in that deletes the user row, so the tests are about what SCIM asks for.
"""

import importlib
import io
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
                sso_subject TEXT, scim_user_name TEXT, scim_external_id TEXT, scim_email_sent BOOLEAN,
                password_reset_code VARCHAR(64), password_reset_code_expires_at TIMESTAMP,
                slack_team_id VARCHAR(32), slack_user_id VARCHAR(32),
                created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW()
            );
            CREATE UNIQUE INDEX ON users (org_id, LOWER(scim_user_name)) WHERE scim_user_name IS NOT NULL;
            CREATE TEMP TABLE org_sso_domains (
                org_id VARCHAR(255), domain VARCHAR(253), verified_at TIMESTAMP
            );
            CREATE TEMP TABLE org_sso_configs (org_id VARCHAR(255) PRIMARY KEY, default_role TEXT);
            CREATE TEMP TABLE org_invitations (org_id VARCHAR(255), email VARCHAR(255), status TEXT,
                                               expires_at TIMESTAMP);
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

    def _remove(org_id, user_id, before=None):
        with db.cursor() as cur:
            if before:
                before(cur)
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
    taken_back, casbin_roles = [], {}
    monkeypatch.setattr(importlib.import_module("services.member_roles"), "permissions_follow_row",
                        lambda org, user, granted=None: taken_back.append((user, granted, org)))
    monkeypatch.setattr(enforcer, "get_user_roles_in_org", lambda user, org: casbin_roles.get(user, []), raising=False)

    with db.cursor() as cur:
        tokens = {org: scim_tokens.issue_token(cur, org, None) for org in (ACME, OTHER)}
    db.commit()

    app = flask.Flask(__name__)
    app.register_blueprint(routes.scim_bp)
    return SimpleNamespace(client=app.test_client(), tokens=tokens, audits=audits, roles=roles, db=db, taken_back=taken_back,
                           casbin_roles=casbin_roles,
                           enforcer=enforcer)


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
    assert (ACME, "register", body["id"], {"email": "ada@example.com"}) in scim.audits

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
    assert (ACME, "scim_user_linked", "u-member", {"email": "Member@example.com"}) in scim.audits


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
    assert (ACME, "remove_member", ACME, {"target_user_id": "u-member", "email": "Member@example.com"}) in scim.audits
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
                               {"fields": ["email", "name", "scim_user_name"],
                                "email": "ada.king@example.com"})


@pytest.mark.parametrize("subject, kept", [("Member@Example.com", None), ("idp-object-id", "idp-object-id")])
def test_a_saml_sign_in_name_that_was_the_old_email_goes_with_it(scim, subject, kept):
    # Kept, SAML sign-in would refuse the renamed person: their new address
    # would belong to an account linked to another identity.
    def stored(set_to=None):
        with scim.db.cursor() as cur:
            if set_to:
                cur.execute("UPDATE users SET sso_subject = %s WHERE id = 'u-member'", (set_to,))
            cur.execute("SELECT sso_subject FROM users WHERE id = 'u-member'")
            value = cur.fetchone()[0]
        scim.db.commit()
        return value

    stored(subject)
    resp = _patch(scim, "u-member", {"op": "replace", "path": "displayName", "value": "Mo Renamed"})
    assert resp.status_code == 200
    assert stored() == subject  # only an email change touches it
    # The same address in other capitals is not a change of address.
    resp = _patch(scim, "u-member", {"op": "replace", "path": 'emails[type eq "work"].value', "value": "member@example.com"})
    assert resp.status_code == 200
    assert stored() == subject
    resp = _patch(scim, "u-member", {"op": "replace", "path": 'emails[type eq "work"].value', "value": "mo.new@example.com"})
    assert resp.status_code == 200
    assert stored() == kept


def test_an_update_that_repeats_the_members_email_is_not_checked_against_the_domains(scim):
    # A member from before SCIM, or one whose domain was since removed: the
    # IdP sends the address they already have with every whole-user update.
    with scim.db.cursor() as cur:
        cur.execute("UPDATE users SET email = 'Mo@unverified.example' WHERE id = 'u-member'")
    scim.db.commit()
    resp = _patch(scim, "u-member", {"op": "replace", "path": "displayName", "value": "Mo Renamed"},
                  {"op": "replace", "path": 'emails[type eq "work"].value', "value": "mo@unverified.example"})
    assert resp.status_code == 200
    assert _user(scim.db, "u-member")[:2] == ("Mo@unverified.example", "Mo Renamed")
    # A different address on that domain is still refused.
    resp = _patch(scim, "u-member", {"op": "replace", "path": 'emails[type eq "work"].value', "value": "mo2@unverified.example"})
    assert resp.status_code == 400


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


def test_another_organizations_invitation_does_not_pass_to_the_account_given_its_address(scim):
    # Whoever holds the invited address accepts the invitation. One sent before
    # the identity provider gave the address to an account was not sent to it.
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES ('another-org', 'Ada@example.com', 'pending', NULL), "
                    "('another-org', 'Grace@example.com', 'pending', NULL), "
                    "('another-org', 'bob@example.com', 'pending', NULL), "
                    "('another-org', 'done@example.com', 'accepted', NULL), "
                    "(%s, 'grace@example.com', 'pending', NULL)", (ACME,))
    scim.db.commit()

    def invitations():
        with scim.db.cursor() as cur:
            cur.execute("SELECT org_id, LOWER(email), status FROM org_invitations ORDER BY org_id, LOWER(email)")
            return cur.fetchall()

    created = _create(scim).get_json()  # ada@example.com
    assert ("another-org", "ada@example.com", "expired") in invitations()
    # The same address in another spelling is no new address: an invitation
    # sent to this account since stays.
    with scim.db.cursor() as cur:
        cur.execute("UPDATE users SET email = 'Ada@example.com' WHERE id = %s", (created["id"],))
        cur.execute("UPDATE org_invitations SET status = 'pending' WHERE LOWER(email) = 'ada@example.com'")
    scim.db.commit()
    same = _patch(scim, created["id"], {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "ada@example.com"})
    assert same.status_code == 200
    assert ("another-org", "ada@example.com", "pending") in invitations()
    with scim.db.cursor() as cur:
        cur.execute("UPDATE org_invitations SET status = 'expired' WHERE LOWER(email) = 'ada@example.com'")
    scim.db.commit()
    assert ("another-org", "grace@example.com", "pending") in invitations()

    moved = _patch(scim, created["id"], {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "grace@example.com"})
    assert moved.status_code == 200
    # Nobody else's invitation and nothing already used. This organization's
    # own goes too: the account is a member already, and left waiting it could
    # be accepted, with its role, by leaving the organization and coming back.
    assert invitations() == [
        ("another-org", "ada@example.com", "expired"), ("another-org", "bob@example.com", "pending"),
        ("another-org", "done@example.com", "accepted"), ("another-org", "grace@example.com", "expired"),
        (ACME, "grace@example.com", "expired"),
    ]


def _leaves_after(monkeypatch, db, read_name):
    """The member moves to another organization right after the named step of the request."""
    from utils.auth import scim_users

    real = getattr(scim_users, read_name)

    def read_then_leave(*args, **kwargs):
        result = real(*args, **kwargs)
        with db.cursor() as cur:
            cur.execute("UPDATE users SET org_id = 'another-org' WHERE id = 'u-member'")
        return result

    monkeypatch.setattr(scim_users, read_name, read_then_leave)


def _invitation_statuses(db):
    with db.cursor() as cur:
        cur.execute("SELECT org_id, LOWER(email), status FROM org_invitations ORDER BY org_id, LOWER(email)")
        return cur.fetchall()


def test_adopting_a_member_uses_up_this_organizations_invitation_to_them(scim):
    # Left waiting, it could be accepted later, with its role, by leaving the
    # organization and coming back. Another organization's was sent to them.
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES (%s, 'MEMBER@example.com', 'pending', NULL), "
                    "('another-org', 'member@example.com', 'pending', NULL)", (ACME,))
    scim.db.commit()
    assert _create(scim, user_name="member@example.com").status_code == 201
    assert _invitation_statuses(scim.db) == [
        ("another-org", "member@example.com", "pending"), (ACME, "member@example.com", "accepted"),
    ]


def test_an_email_change_for_a_member_who_just_left_expires_nobodys_invitation(scim, monkeypatch):
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES ('another-org', 'grace@example.com', 'pending', NULL)")
    scim.db.commit()
    _leaves_after(monkeypatch, scim.db, "get_user")
    resp = _patch(scim, "u-member", {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "grace@example.com"})
    assert resp.status_code == 404
    assert _user(scim.db, "u-member")[0] == "Member@example.com"
    assert _invitation_statuses(scim.db) == [("another-org", "grace@example.com", "pending")]


def test_adopting_a_member_who_just_left_is_a_conflict_not_a_crash(scim, monkeypatch):
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES (%s, 'member@example.com', 'pending', NULL)", (ACME,))
    scim.db.commit()
    _leaves_after(monkeypatch, scim.db, "_name_from")  # after the member was found
    resp = _create(scim, user_name="member@example.com")
    assert resp.status_code == 409
    assert _user(scim.db, "u-member")[5] is None  # no userName was stored
    assert _invitation_statuses(scim.db) == [(ACME, "member@example.com", "pending")]


def test_an_email_change_ends_what_signs_in_by_the_old_address(scim):
    # A password, a reset code and a Slack link are obtained through the address. Kept, whoever held it for a
    # moment (the token can move a member to an address and back) keeps a way
    # into the account, also after the member is made an admin.
    def credentials():
        with scim.db.cursor() as cur:
            cur.execute("SELECT password_hash, password_reset_code, password_reset_code_expires_at, "
                        "slack_team_id, slack_user_id FROM users WHERE id = 'u-member'")
            return cur.fetchone()

    with scim.db.cursor() as cur:
        cur.execute("UPDATE users SET password_reset_code = 'code', password_reset_code_expires_at = NOW(), "
                    "slack_team_id = 'T1', slack_user_id = 'U1' WHERE id = 'u-member'")
    scim.db.commit()
    kept = credentials()
    renamed = _patch(scim, "u-member", {"op": "Replace", "path": "displayName", "value": "Mo M."})
    assert renamed.status_code == 200
    assert credentials() == kept

    moved = _patch(scim, "u-member", {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "mo@example.com"})
    assert moved.status_code == 200
    password_hash, *bound_to_the_address = credentials()
    assert password_hash not in ("pw-member", "", None)
    assert bound_to_the_address == [None, None, None, None]


def test_patching_a_user_who_is_gone_is_not_found(scim):
    resp = _patch(scim, "no-such-user", {"op": "replace", "path": "active", "value": True})
    assert resp.status_code == 404


def test_a_scim_token_route_does_not_exist_for_groups(scim):
    assert scim.client.get("/scim/v2/Groups", headers=_auth(scim)).status_code == 404


# ---------------------------------------------------------------------------
# Found in review
# ---------------------------------------------------------------------------

def test_a_filter_value_is_read_as_a_json_string(scim):
    _create(scim, user_name="jos\u00e9@example.com")
    resp = scim.client.get("/scim/v2/Users", headers=_auth(scim),
                           query_string={"filter": 'userName eq "jos\\u00e9@example.com"'})
    assert resp.get_json()["totalResults"] == 1
    resp = scim.client.get("/scim/v2/Users", headers=_auth(scim),
                           query_string={"filter": 'userName eq "bad\\x"'})
    assert resp.status_code == 400
    assert resp.get_json()["scimType"] == "invalidFilter"


def test_an_email_that_is_not_the_work_one_is_not_the_account_email(scim):
    resp = _create(scim, emails=[{"type": "home", "primary": True, "value": "ada@other.example"}])
    assert resp.status_code == 201
    assert _user(scim.db, resp.get_json()["id"])[0] == "ada@example.com"


def test_a_body_sent_in_chunks_is_still_capped(scim):
    # A chunked request declares no length; the server marks its stream as ended.
    body = b'{"userName": "ada@example.com", "displayName": "' + b"x" * (70 * 1024) + b'"}'
    resp = scim.client.post("/scim/v2/Users", input_stream=io.BytesIO(body), headers=_auth(scim),
                            content_type="application/scim+json",
                            environ_overrides={"wsgi.input_terminated": True, "CONTENT_LENGTH": ""})
    assert resp.status_code == 413
    assert _count(scim.db) == 2


def test_an_account_whose_role_cannot_be_given_is_not_kept(scim, monkeypatch):
    def _fail(*_):
        raise RuntimeError("policy store down")

    monkeypatch.setattr(scim.enforcer, "assign_role_to_user", _fail)
    assert _create(scim).status_code == 500
    assert _count(scim.db) == 2
    # A role written before the failure is taken back: nobody holds that id.
    assert [(role, org) for _, role, org in scim.taken_back] == [("editor", ACME)]
    # The identity provider retries, and this time it works.
    monkeypatch.setattr(scim.enforcer, "assign_role_to_user", lambda *a: scim.roles.append(a))
    assert _create(scim).status_code == 201
    assert len(scim.roles) == 1


def test_the_deployments_member_limit_applies(scim, monkeypatch):
    seen = []

    def _refuse(org_id, count):
        seen.append((org_id, count))
        return False, "Seat limit reached"

    hooks = importlib.import_module("utils.hooks")
    monkeypatch.setattr(hooks, "get_hook", lambda name: _refuse)
    monkeypatch.setattr(importlib.import_module("utils.auth.scim_users"), "get_hook", lambda name: _refuse)
    resp = _create(scim)
    assert resp.status_code == 403
    assert resp.get_json()["detail"] == "Seat limit reached"
    assert seen == [(ACME, 2)]
    assert _count(scim.db) == 2
    # Their own pending invitation is not a second seat; someone else's is one.
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES (%s, 'Ada@example.com', 'pending'), "
                    "(%s, 'bob@example.com', 'pending')", (ACME, ACME))
    scim.db.commit()
    _create(scim)
    assert seen[-1] == (ACME, 3)
    # Linking someone who is already a member adds nobody.
    assert _create(scim, user_name="member@example.com").status_code == 201


def test_one_half_of_a_name_does_not_replace_the_name(scim):
    resp = _patch(scim, "u-member", {"op": "replace", "path": "name.familyName", "value": "King"})
    assert resp.status_code == 200
    assert _user(scim.db, "u-member")[1] == "Mo Member"
    _patch(scim, "u-member", {"op": "replace", "path": "name.givenName", "value": "Mo"},
           {"op": "replace", "path": "name.familyName", "value": "King"})
    assert _user(scim.db, "u-member")[1] == "Mo King"


def test_a_member_from_before_scim_is_renamed_with_their_email(scim):
    # The IdP links them by their email, which is then the stored userName.
    assert _create(scim, user_name="member@example.com").status_code == 201
    resp = _patch(scim, "u-member", {"op": "replace", "path": "userName", "value": "mo.king@example.com"})
    assert resp.status_code == 200
    row = _user(scim.db, "u-member")
    assert row[0] == "mo.king@example.com"
    assert row[5] == "mo.king@example.com"


def test_a_first_username_does_not_replace_the_email(scim):
    # No userName is stored (never linked, or SCIM was turned off and on), so
    # nothing says the IdP's name and the email were ever the same.
    resp = _patch(scim, "u-member", {"op": "replace", "path": "userName", "value": "mmember@example.com"})
    assert resp.status_code == 200
    row = _user(scim.db, "u-member")
    assert row[0] == "Member@example.com"
    assert row[5] == "mmember@example.com"
    # Nor is it checked as an email: it is only a name.
    resp = _patch(scim, "u-member", {"op": "replace", "path": "userName", "value": "mmember@corp.onmicrosoft.test"})
    assert resp.status_code == 200
    assert _user(scim.db, "u-member")[0] == "Member@example.com"


def test_a_patch_writes_only_what_it_changes(scim):
    created = _create(scim).get_json()
    with scim.db.cursor() as cur:  # another request changes the externalId meanwhile
        cur.execute("UPDATE users SET scim_external_id = 'changed-elsewhere' WHERE id = %s", (created["id"],))
    scim.db.commit()
    stale = (created["id"], "ada@example.com", "Ada Lovelace", "ada@example.com", "ada.l", None)
    scim_users = importlib.import_module("utils.auth.scim_users")
    with scim.db.cursor() as cur:
        scim_users.update_user(cur, ACME, stale, {"display": "Ada King"})
    scim.db.commit()
    row = _user(scim.db, created["id"])
    assert row[1] == "Ada King"
    assert row[6] == "changed-elsewhere"


def test_removing_a_schema_qualified_external_id_clears_it(scim):
    created = _create(scim).get_json()
    resp = _patch(scim, created["id"], {
        "op": "remove", "path": "urn:ietf:params:scim:schemas:core:2.0:User:externalId"})
    assert resp.status_code == 200
    assert _user(scim.db, created["id"])[6] is None


def test_the_audit_trail_names_who_was_removed(scim):
    resp = scim.client.delete("/scim/v2/Users/u-member", headers=_auth(scim))
    assert resp.status_code == 204
    assert scim.audits[-1] == (ACME, "remove_member", ACME,
                               {"target_user_id": "u-member", "email": "Member@example.com"})


def test_an_admins_email_is_not_changed_over_scim(scim):
    # Whoever holds the token could otherwise reset an admin's password to their own mailbox.
    resp = _patch(scim, "u-admin", {"op": "replace", "path": 'emails[type eq "work"].value',
                                    "value": "mallory@example.com"})
    assert resp.status_code == 400
    assert resp.get_json()["scimType"] == "mutability"
    assert _user(scim.db, "u-admin")[0] == "admin@example.com"
    # A renamed userName is kept, without moving the email with it.
    resp = _patch(scim, "u-admin", {"op": "replace", "path": "userName", "value": "mallory@example.com"})
    assert resp.status_code == 200
    row = _user(scim.db, "u-admin")
    assert row[0] == "admin@example.com"
    assert row[5] == "mallory@example.com"


@pytest.mark.parametrize("new_email", ["mallory@example.com", "mallory@unverified.example"])
def test_an_admin_renamed_in_the_idp_keeps_their_email_and_gets_the_rest(scim, new_email):
    # userName, name and work email change together in the IdP. Refused whole,
    # every later update of this admin would fail until someone stepped in.
    resp = _patch(scim, "u-admin",
                  {"op": "replace", "path": "userName", "value": "ann.new@example.com"},
                  {"op": "replace", "path": "displayName", "value": "Ann New"},
                  {"op": "replace", "path": 'emails[type eq "work"].value', "value": new_email})
    assert resp.status_code == 200
    assert resp.get_json()["emails"][0]["value"] == "admin@example.com"  # what the IdP is told
    assert _user(scim.db, "u-admin")[:2] == ("admin@example.com", "Ann New")
    assert _user(scim.db, "u-admin")[5] == "ann.new@example.com"
    # The whole user at once, as authentik and Okta send it, again and again.
    whole = _entra_user(user_name="ann.new@example.com", emails=[{"type": "work", "primary": True, "value": new_email}])
    for _ in range(2):
        resp = scim.client.put("/scim/v2/Users/u-admin", headers=_auth(scim), json=whole)
        assert resp.status_code == 200
        assert _user(scim.db, "u-admin")[0] == "admin@example.com"
    # Asked for on its own, with or without "active", it is still refused.
    resp = _patch(scim, "u-admin", {"op": "replace", "path": "active", "value": True},
                  {"op": "replace", "path": 'emails[type eq "work"].value', "value": new_email})
    assert resp.status_code == 400


def test_a_display_name_that_is_an_email_does_not_complete_a_name(scim):
    resp = _patch(scim, "u-member", {"op": "replace", "path": "displayName", "value": "mo.king@example.com"},
                  {"op": "replace", "path": "name.familyName", "value": "King"})
    assert resp.status_code == 200
    assert _user(scim.db, "u-member")[1] == "Mo Member"


def test_turning_scim_off_forgets_the_idps_names(scim):
    created = _create(scim).get_json()
    other = scim.client.post("/scim/v2/Users", headers=_auth(scim, OTHER), json=_entra_user(
        user_name="zoe@other.example", emails=[{"type": "work", "primary": True, "value": "zoe@other.example"}]))
    assert other.status_code == 201
    assert _patch(scim, "u-member", {"op": "replace", "path": 'emails[type eq "work"].value',
                                     "value": "member@example.com"}).status_code == 200
    with scim.db.cursor() as cur:
        cur.execute("SELECT scim_user_name, scim_email_sent FROM users WHERE id = 'u-member'")
        assert cur.fetchone() == (None, True)
        assert scim_tokens.revoke_token(cur, ACME) is True
    scim.db.commit()
    row = _user(scim.db, created["id"])
    assert row[5] is None
    assert row[6] is None
    assert row[0] == "ada@example.com"
    # A member found by email and sent only a work email had no name stored,
    # only the mark that the provider sends one: gone as well.
    with scim.db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s AND scim_email_sent IS NOT NULL", (ACME,))
        assert cur.fetchone()[0] == 0
    # Only this organization: the other one keeps its names and its token.
    theirs = _user(scim.db, other.get_json()["id"])
    assert theirs[5] == "zoe@other.example"
    assert theirs[6] is not None
    assert scim.client.get("/scim/v2/Users", headers=_auth(scim, OTHER)).status_code == 200
    with scim.db.cursor() as cur:
        assert scim_tokens.scim_enabled(cur, OTHER) is True
        assert scim_tokens.scim_enabled(cur, ACME) is False


def test_a_write_that_finds_scim_turned_off_is_refused(scim, monkeypatch):
    # The token passed the check, then SCIM was turned off before the write began.
    routes = importlib.import_module("routes.scim.scim_routes")
    monkeypatch.setattr(routes, "hold_token", lambda cur, org_id, digest: False)
    assert _create(scim).status_code == 401
    resp = _patch(scim, "u-member", {"op": "replace", "path": "userName", "value": "mo@example.com"})
    assert resp.status_code == 401
    assert _count(scim.db) == 2
    assert _user(scim.db, "u-member")[5] is None


def test_an_admin_in_the_permission_store_alone_keeps_their_email(scim):
    # The role column and the permission store are written one after the other.
    scim.casbin_roles["u-member"] = ["admin"]
    resp = _patch(scim, "u-member", {"op": "replace", "path": 'emails[type eq "work"].value',
                                     "value": "mallory@example.com"})
    assert resp.status_code == 400
    assert resp.get_json()["scimType"] == "mutability"


def test_an_admin_can_be_given_a_username_that_is_not_an_email(scim):
    resp = _patch(scim, "u-admin", {"op": "replace", "path": "userName", "value": "admin@corp.onmicrosoft.test"})
    assert resp.status_code == 200
    row = _user(scim.db, "u-admin")
    assert (row[0], row[5]) == ("admin@example.com", "admin@corp.onmicrosoft.test")


def test_provisioning_someone_uses_up_their_invitation(scim):
    with scim.db.cursor() as cur:
        cur.execute("INSERT INTO org_invitations VALUES (%s, 'Ada@example.com', 'pending'), "
                    "(%s, 'bob@example.com', 'pending')", (ACME, ACME))
    scim.db.commit()
    assert _create(scim).status_code == 201
    with scim.db.cursor() as cur:
        cur.execute("SELECT email, status FROM org_invitations ORDER BY email")
        assert cur.fetchall() == [("Ada@example.com", "accepted"), ("bob@example.com", "pending")]


def test_a_request_held_open_across_a_token_replacement_writes_nothing(scim, monkeypatch):
    # Authenticated with the old token, then the admin replaced it: the
    # organization still has a token, but not the one this request showed.
    routes = importlib.import_module("routes.scim.scim_routes")
    old = scim.tokens[ACME]
    real = routes.org_for_token

    def replaced_after_the_check(cur, bearer):
        found = real(cur, bearer)
        scim_tokens.issue_token(cur, ACME, None)
        return found

    monkeypatch.setattr(routes, "org_for_token", replaced_after_the_check)
    headers = {"Authorization": "Bearer " + old}
    assert scim.client.post("/scim/v2/Users", json=_entra_user(), headers=headers).status_code == 401
    monkeypatch.setattr(routes, "org_for_token", real)
    removal = scim.client.delete("/scim/v2/Users/u-member", headers=headers)
    assert removal.status_code == 401
    assert _count(scim.db) == 2


@pytest.mark.parametrize("send", [
    pytest.param(lambda scim: scim.client.delete("/scim/v2/Users/u-member", headers=_auth(scim)), id="delete"),
    pytest.param(lambda scim: _patch(scim, "u-member", {"op": "replace", "path": "active", "value": False}),
                 id="deactivate"),
    pytest.param(lambda scim: scim.client.put("/scim/v2/Users/u-member", headers=_auth(scim),
                                              json=_entra_user("member@example.com", active=False)), id="put"),
])
def test_a_removal_checks_the_token_again_inside_its_transaction(scim, monkeypatch, send):
    routes = importlib.import_module("routes.scim.scim_routes")
    monkeypatch.setattr(routes, "hold_token", lambda cur, org_id, digest: False)
    assert send(scim).status_code == 401
    assert _count(scim.db) == 2


def _put(scim, user_id, body, org=ACME):
    return scim.client.put(f"/scim/v2/Users/{user_id}", json=body, headers=_auth(scim, org))


def test_put_replaces_what_aurora_keeps(scim):
    created = _create(scim).get_json()
    resp = _put(scim, created["id"], {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": "ada.king@example.com", "active": True,
        "name": {"givenName": "Ada", "familyName": "King"},
        "emails": [{"value": "ada.king@example.com", "type": "work", "primary": True}],
    })
    assert resp.status_code == 200
    row = _user(scim.db, created["id"])
    assert (row[0], row[1], row[5]) == ("ada.king@example.com", "Ada King", "ada.king@example.com")
    # Left out of a PUT means the user no longer has it.
    assert row[6] is None
    assert resp.get_json()["userName"] == "ada.king@example.com"


def test_put_with_active_false_removes_the_account(scim):
    # authentik and Okta's custom SCIM apps deactivate with a PUT, not a PATCH.
    created = _create(scim).get_json()
    resp = _put(scim, created["id"], _entra_user(active=False))
    assert resp.status_code == 200
    assert resp.get_json()["active"] is False
    assert _user(scim.db, created["id"]) is None
    assert scim.audits[-1][1] == "remove_member"


def test_put_needs_a_user_name_and_stays_in_its_organization(scim):
    created = _create(scim).get_json()
    assert _put(scim, created["id"], {"active": True}).status_code == 400
    assert _put(scim, created["id"], _entra_user(), org=OTHER).status_code == 404
    assert _put(scim, "u-other", _entra_user()).status_code == 404


def test_a_renamed_user_name_leaves_a_work_email_the_idp_sent(scim):
    # userName and work email were the same address; only the sign-in name changed.
    created = _create(scim, emails=[{"value": "ada@example.com", "type": "work"}]).get_json()
    resp = _patch(scim, created["id"], {"op": "replace", "path": "userName", "value": "ada.king@example.com"})
    assert resp.status_code == 200
    row = _user(scim.db, created["id"])
    assert (row[0], row[5]) == ("ada@example.com", "ada.king@example.com")


def test_a_renamed_user_name_is_a_renamed_email_when_no_email_was_ever_sent(scim):
    created = _create(scim).get_json()
    _patch(scim, created["id"], {"op": "replace", "path": "userName", "value": "ada.king@example.com"})
    assert _user(scim.db, created["id"])[0] == "ada.king@example.com"
    # From the first separate email on, the userName no longer moves it.
    _patch(scim, created["id"], {"op": "replace", "path": 'emails[type eq "work"].value',
                                 "value": "ada.king@example.com"})
    _patch(scim, created["id"], {"op": "replace", "path": "userName", "value": "ada.q@example.com"})
    row = _user(scim.db, created["id"])
    assert (row[0], row[5]) == ("ada.king@example.com", "ada.q@example.com")


def test_a_member_adopted_with_a_work_email_keeps_it_when_renamed(scim):
    # Mo had an account before SCIM; the IdP's first POST carries the work email.
    adopted = _create(scim, user_name="member@example.com",
                      emails=[{"value": "member@example.com", "type": "work"}])
    assert adopted.get_json()["id"] == "u-member"
    _patch(scim, "u-member", {"op": "replace", "path": "userName", "value": "mo.new@example.com"})
    row = _user(scim.db, "u-member")
    assert (row[0].lower(), row[5]) == ("member@example.com", "mo.new@example.com")


def test_a_primary_address_of_no_particular_kind_is_the_email(scim):
    # authentik: userName is a short name, the one address is "other" and primary.
    resp = _create(scim, user_name="ada", emails=[{"value": "ada@example.com", "type": "other", "primary": True}])
    assert resp.status_code == 201
    assert _user(scim.db, resp.get_json()["id"])[0] == "ada@example.com"
