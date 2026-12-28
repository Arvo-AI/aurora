"""Account resolution rules for SAML SSO (utils/auth/saml_sso.py).

The org a login lands in comes from the ACS URL whose certificate verified the
assertion; these tests pin what happens to the *user* once that's established.
"""

from __future__ import annotations

import psycopg2.errors
import pytest

from utils.auth import saml_sso as sso


class FakeCursor:
    """Just enough of a cursor for resolve_user / org_requires_sso / discovery."""

    def __init__(self, users=None, domains=None, configs=None):
        self.users = users or []        # dicts: id, email, org_id, sso_subject
        self.domains = domains or []    # dicts: org_id, domain, verified
        self.configs = configs or {}    # org_id -> dict(enabled, require_sso)
        self.race_winner = None
        self.scim_orgs = set()          # orgs that hold a SCIM token
        self._result = []

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        if sql.startswith("SELECT 1 FROM org_sso_domains"):
            org_id, domain = params
            self._result = [(1,)] if any(
                d["org_id"] == org_id and d["domain"] == domain and d["verified"] for d in self.domains
            ) else []
        elif sql.startswith("SELECT id FROM users WHERE org_id"):
            org_id, subject = params
            self._result = [(u["id"],) for u in self.users if u["org_id"] == org_id and u["sso_subject"] == subject]
        elif sql.startswith("SELECT id, org_id, sso_subject FROM users"):
            (email,) = params
            self._result = [(u["id"], u["org_id"], u["sso_subject"]) for u in self.users if u["email"].lower() == email]
        elif sql.startswith("UPDATE users SET sso_subject"):
            subject, user_id = params
            user = next(u for u in self.users if u["id"] == user_id)
            user["sso_subject"] = subject
            if "must_change_password = FALSE" in sql:
                user["must_change_password"] = False
            self._result = []
        elif sql.startswith("UPDATE users SET name"):
            # The guard has to live in the SQL: a SELECT-then-UPDATE would race.
            if "starts_with" not in sql:
                raise AssertionError(f"name update lost its guard: {sql}")
            name, user_id, _unchanged, _extension = params
            user = next(u for u in self.users if u["id"] == user_id)
            current = user.get("name") or ""
            if current != name and (current == "" or name.startswith(current + " ")):
                user["name"] = name
            self._result = []
        elif sql.startswith("SELECT 1 FROM org_scim_tokens"):
            self._result = [(1,)] if params[0] in self.scim_orgs else []
        elif sql.startswith(("SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            self._result = []
        elif sql.startswith("INSERT INTO users"):
            email, _pw, name, _role, org_id, subject, _scim_name, _scim_external = params
            # Simulates a concurrent login committing the same user first.
            if self.race_winner:
                self.users.append(self.race_winner)
                self.race_winner = None
                raise psycopg2.errors.UniqueViolation()
            new_id = f"uid-{len(self.users) + 1}"
            self.users.append({
                "id": new_id, "email": email, "name": name, "org_id": org_id, "sso_subject": subject,
            })
            self._result = [(new_id,)]
        elif sql.startswith("SELECT 1 FROM org_sso_configs c"):
            org_id, domain = params
            cfg = self.configs.get(org_id) or {}
            ok = cfg.get("enabled") and cfg.get("require_sso") and any(
                d["org_id"] == org_id and d["domain"] == domain and d["verified"] for d in self.domains
            )
            self._result = [(1,)] if ok else []
        elif sql.startswith("SELECT d.org_id FROM org_sso_domains d"):
            (domain,) = params
            self._result = [
                (d["org_id"],) for d in self.domains
                if d["domain"] == domain and d["verified"] and (self.configs.get(d["org_id"]) or {}).get("enabled")
            ]
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)


def _identity(subject="sub-1", email="first.last@example.com", name="First Last"):
    return {"subject": subject, "email": email, "name": name}


class _Auth:
    def __init__(self, attrs, name_id="", friendly=None):
        self._attrs = attrs
        self._name_id = name_id
        self._friendly = friendly or {}

    def get_attributes(self):
        return self._attrs

    def get_friendlyname_attributes(self):
        return self._friendly

    def get_nameid(self):
        return self._name_id


class TestExtractIdentity:
    def test_first_name_only_claim_does_not_hide_surname(self):
        # Okta/Google often map `name` to the given name and send the surname separately.
        auth = _Auth({
            "name": ["First"],
            "firstName": ["First"],
            "lastName": ["Last"],
            "email": ["first.last@example.com"],
        })
        assert sso.extract_identity(auth)["name"] == "First Last"

    def test_entra_givenname_and_surname_are_joined(self):
        auth = _Auth({
            "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname": ["First"],
            "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname": ["Last"],
            "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": ["first.last@example.com"],
            "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": ["first.last@example.com"],
        }, name_id="first.last@example.com")
        identity = sso.extract_identity(auth)
        assert identity["name"] == "First Last"
        assert identity["email"] == "first.last@example.com"

    def test_multiword_surname_already_in_display_name_is_not_repeated(self):
        auth = _Auth({"displayName": ["Ada van Dyke"], "surname": ["van Dyke"]})
        assert sso.extract_identity(auth)["name"] == "Ada van Dyke"

    @pytest.mark.parametrize("display,surname", [
        ("Lovelace, Ada", "Lovelace"),
        ("José García", "Garcia"),
        ("Sean O\u2019Brien", "O'Brien"),
        ("Lovelace", "Lovelace"),
    ])
    def test_punctuated_or_accented_display_name_is_not_extended(self, display, surname):
        # Token matching misses commas, accents, and curly apostrophes.
        auth = _Auth({"displayName": [display], "sn": [surname]})
        assert sso.extract_identity(auth)["name"] == display

    def test_exact_key_wins_over_an_earlier_different_casing(self):
        auth = _Auth({
            "GivenName": ["Wrong"],
            "givenName": ["First"],
            "sn": ["Last"],
        })
        assert sso.extract_identity(auth)["name"] == "First Last"

    def test_empty_exact_key_falls_through_to_the_other_casing(self):
        auth = _Auth({"givenName": [" "], "GivenName": ["First"], "sn": ["Last"]})
        assert sso.extract_identity(auth)["name"] == "First Last"

    def test_display_name_with_middle_name_is_kept(self):
        auth = _Auth({
            "displayName": ["First Q. Last"],
            "givenName": ["First"],
            "sn": ["Last"],
        })
        assert sso.extract_identity(auth)["name"] == "First Q. Last"

    def test_friendly_name_surname_and_oid_given_name(self):
        auth = _Auth(
            {"urn:oid:2.5.4.42": ["First"]},
            friendly={"surname": ["Last"], "mail": ["first.last@example.com"]},
        )
        identity = sso.extract_identity(auth)
        assert identity["name"] == "First Last"
        assert identity["email"] == "first.last@example.com"

    def test_underscore_and_case_variants(self):
        auth = _Auth({"First_Name": ["First"], "Last_Name": ["Last"]})
        assert sso.extract_identity(auth)["name"] == "First Last"

    def test_email_shaped_name_claim_is_not_a_personal_name(self):
        auth = _Auth({
            "name": ["first.last@example.com"],
            "givenName": ["First"],
        })
        assert sso.extract_identity(auth)["name"] == "First"


ACME_DOMAIN = {"org_id": "org-acme", "domain": "example.com", "verified": True}


class TestResolveUser:
    def test_first_login_provisions_into_org(self):
        cur = FakeCursor(domains=[ACME_DOMAIN])
        user_id, created = sso.resolve_user(cur, "org-acme", _identity(), "viewer")
        assert created is True
        assert cur.users == [{
            "id": user_id, "email": "first.last@example.com", "name": "First Last",
            "org_id": "org-acme", "sso_subject": "sub-1",
        }]

    def test_concurrent_first_login_resolves_to_winner(self):
        cur = FakeCursor(domains=[ACME_DOMAIN])
        cur.race_winner = {"id": "uid-tab1", "email": "first.last@example.com", "org_id": "org-acme", "sso_subject": "sub-1"}
        assert sso.resolve_user(cur, "org-acme", _identity(), "viewer") == ("uid-tab1", False)

    def test_with_scim_on_a_first_login_does_not_create_an_account(self):
        # Removed by the IdP over SCIM, but still able to reach the SAML app.
        cur = FakeCursor(domains=[ACME_DOMAIN])
        cur.scim_orgs.add("org-acme")
        identity = _identity()
        with pytest.raises(sso.SsoError) as refused:
            sso.resolve_user(cur, "org-acme", identity, "viewer")
        assert refused.value.code == "not_provisioned"
        assert cur.users == []

    def test_with_scim_on_a_provisioned_member_is_linked_by_email(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "name": "First Last",
                    "org_id": "org-acme", "sso_subject": None}],
        )
        cur.scim_orgs.add("org-acme")
        assert sso.resolve_user(cur, "org-acme", _identity(), "viewer") == ("uid-a", False)
        assert cur.users[0]["sso_subject"] == "sub-1"

    def test_scim_in_another_org_changes_nothing_here(self):
        cur = FakeCursor(domains=[ACME_DOMAIN])
        cur.scim_orgs.add("org-other")
        assert sso.resolve_user(cur, "org-acme", _identity(), "viewer")[1] is True

    def test_returning_user_matched_by_subject_not_email(self):
        # The IdP renamed the user's address; the immutable subject still matches.
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "old.name@example.com", "name": "First",
                    "org_id": "org-acme", "sso_subject": "sub-1"}],
        )
        assert sso.resolve_user(cur, "org-acme", _identity(email="new.name@example.com"), "viewer") == ("uid-a", False)
        # The IdP's full name replaces a first-name-only value from an earlier login.
        assert cur.users[0]["name"] == "First Last"

    def test_returning_login_does_not_replace_full_name_with_given_name(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "name": "First Last",
                    "org_id": "org-acme", "sso_subject": "sub-1"}],
        )
        assert sso.resolve_user(cur, "org-acme", _identity(name="First"), "viewer") == ("uid-a", False)
        assert cur.users[0]["name"] == "First Last"

    def test_returning_login_keeps_name_when_idp_omits_it(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "name": "First Last",
                    "org_id": "org-acme", "sso_subject": "sub-1"}],
        )
        identity = _identity(name=None)
        assert sso.resolve_user(cur, "org-acme", identity, "viewer") == ("uid-a", False)
        assert cur.users[0]["name"] == "First Last"

    def test_linking_invited_member_does_not_overwrite_name(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "name": "Invited Name",
                    "org_id": "org-acme", "sso_subject": None}],
        )
        assert sso.resolve_user(cur, "org-acme", _identity(name="First Last"), "viewer") == ("uid-a", False)
        assert cur.users[0]["name"] == "Invited Name"

    def test_second_login_keeps_a_stored_full_name(self):
        # The link above is the first login. The next one matches sso_subject.
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "name": "Invited Name",
                    "org_id": "org-acme", "sso_subject": "sub-1"}],
        )
        assert sso.resolve_user(cur, "org-acme", _identity(name="First Last"), "viewer") == ("uid-a", False)
        assert cur.users[0]["name"] == "Invited Name"

    def test_existing_password_member_gets_linked(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "First.Last@example.com", "org_id": "org-acme",
                    "sso_subject": None, "must_change_password": True}],
        )
        assert sso.resolve_user(cur, "org-acme", _identity(), "viewer") == ("uid-a", False)
        assert cur.users[0]["sso_subject"] == "sub-1"
        # Invited with a temp password; SSO now owns sign-in.
        assert cur.users[0]["must_change_password"] is False

    def test_member_linked_to_other_subject_is_refused(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-a", "email": "first.last@example.com", "org_id": "org-acme", "sso_subject": "sub-OLD"}],
        )
        identity = _identity(subject="sub-NEW")
        with pytest.raises(sso.SsoError) as exc:
            sso.resolve_user(cur, "org-acme", identity, "viewer")
        assert exc.value.code == "identity_mismatch"

    def test_account_in_another_org_is_never_moved(self):
        cur = FakeCursor(
            domains=[ACME_DOMAIN],
            users=[{"id": "uid-b", "email": "first.last@example.com", "org_id": "org-other", "sso_subject": None}],
        )
        identity = _identity()
        with pytest.raises(sso.SsoError) as exc:
            sso.resolve_user(cur, "org-acme", identity, "viewer")
        assert exc.value.code == "account_in_other_org"
        assert cur.users[0]["org_id"] == "org-other"

    @pytest.mark.parametrize("domains", [
        [],                                                               # never claimed
        [{"org_id": "org-acme", "domain": "example.com", "verified": False}],  # claimed, unverified
        [{"org_id": "org-other", "domain": "example.com", "verified": True}],  # someone else's
    ])
    def test_unverified_domain_is_refused(self, domains):
        # Otherwise any org's IdP could assert any victim's address.
        cur = FakeCursor(domains=domains)
        identity = _identity()
        with pytest.raises(sso.SsoError) as exc:
            sso.resolve_user(cur, "org-acme", identity, "viewer")
        assert exc.value.code == "domain_not_allowed"
        assert cur.users == []

    @pytest.mark.parametrize("field,code", [("subject", "missing_subject"), ("email", "missing_email")])
    def test_missing_identity_fields(self, field, code):
        identity = _identity()
        identity[field] = ""
        cur = FakeCursor(domains=[ACME_DOMAIN])
        with pytest.raises(sso.SsoError) as exc:
            sso.resolve_user(cur, "org-acme", identity, "viewer")
        assert exc.value.code == code


class TestRequireSso:
    def test_blocks_only_enabled_required_verified_domain(self):
        cur = FakeCursor(domains=[ACME_DOMAIN], configs={"org-acme": {"enabled": True, "require_sso": True}})
        assert sso.org_requires_sso(cur, "org-acme", "First.Last@example.com") is True
        assert sso.org_requires_sso(cur, "org-acme", "contractor@example.org") is False
        assert sso.org_requires_sso(cur, None, "first.last@example.com") is False

    def test_not_required_when_toggle_off(self):
        cur = FakeCursor(domains=[ACME_DOMAIN], configs={"org-acme": {"enabled": True, "require_sso": False}})
        assert sso.org_requires_sso(cur, "org-acme", "first.last@example.com") is False


class TestDiscovery:
    def test_routes_by_verified_domain_of_enabled_org(self):
        cur = FakeCursor(domains=[ACME_DOMAIN], configs={"org-acme": {"enabled": True}})
        assert sso.find_org_for_email(cur, "First.Last@Example.com") == "org-acme"

    def test_disabled_or_unknown_domain_has_no_route(self):
        cur = FakeCursor(domains=[ACME_DOMAIN], configs={"org-acme": {"enabled": False}})
        assert sso.find_org_for_email(cur, "first.last@example.com") is None
        assert sso.find_org_for_email(cur, "not-an-email") is None


class TestPasswordLoginWhenSsoRequired:
    @pytest.fixture
    def login(self, monkeypatch):
        import sys
        from unittest.mock import MagicMock

        import bcrypt

        # auth_routes builds its rate limiter at import; memory:// avoids Redis.
        monkeypatch.setenv("REDIS_URL", "memory://")
        for heavy in ("celery_config", "celery", "routes.audit_routes"):
            sys.modules.setdefault(heavy, MagicMock())
        from flask import Flask
        from routes import auth_routes

        def _client(role, requires_sso):
            row = ("uid-1", "first.last@example.com", "First Last",
                   bcrypt.hashpw(b"pw-123456", bcrypt.gensalt()).decode(),
                   role, "org-acme", "acme", False, True, False)
            cur = MagicMock()
            cur.fetchall.return_value = [row]
            conn = MagicMock()
            conn.cursor.return_value.__enter__.return_value = cur
            monkeypatch.setattr(auth_routes, "connect_to_db_as_user", lambda: conn)
            monkeypatch.setattr(auth_routes, "record_audit_event", MagicMock())
            monkeypatch.setattr(auth_routes, "org_requires_sso", lambda *_a: requires_sso)
            app = Flask(__name__)  # NOSONAR
            app.register_blueprint(auth_routes.auth_bp)
            return app.test_client().post(
                "/api/auth/login", json={"email": "first.last@example.com", "password": "pw-123456"},
            )
        return _client

    def test_member_is_sent_to_sso(self, login):
        resp = login("viewer", True)
        assert resp.status_code == 403
        assert resp.get_json() == {"error": "sso_required"}

    def test_admin_keeps_break_glass_password_login(self, login):
        assert login("admin", True).status_code == 200

    def test_unaffected_when_not_required(self, login):
        assert login("viewer", False).status_code == 200


class TestSplitCerts:
    def test_bundle_and_junk(self):
        a = "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----"
        b = "-----BEGIN CERTIFICATE-----\nBBB\n-----END CERTIFICATE-----"
        assert sso.split_certs(f"junk\n{a}\n\n{b}\ntrailing") == [a, b]
        assert sso.split_certs("") == []

    def test_repeated_begin_markers_stay_linear(self):
        # The admin-supplied field must not trigger regex backtracking.
        hostile = "-----BEGIN CERTIFICATE-----" * 50_000
        assert sso.split_certs(hostile) == []


class TestDomainNormalization:
    @pytest.mark.parametrize("raw,expected", [
        ("Example.COM", "example.com"),
        ("  sub.example.com. ", "sub.example.com"),
        ("http://example.com", ""),
        ("example", ""),
        ("-bad.example.com", ""),
        ("10.0.0.1", ""),
        (None, ""),
    ])
    def test_normalize(self, raw, expected):
        assert sso.normalize_domain(raw) == expected


class TestPublicBackendUrl:
    def test_localhost_uses_ngrok(self, monkeypatch):
        monkeypatch.setenv("NGROK_URL", "https://tunnel.example.dev/")
        monkeypatch.setenv("NEXT_PUBLIC_BACKEND_URL", "http://localhost:5080")
        assert sso.public_backend_url() == "https://tunnel.example.dev"
        urls = sso.sp_urls("org-1")
        assert urls["acsUrl"] == "https://tunnel.example.dev/api/auth/saml/acs/org-1"
        assert urls["entityId"] == "https://tunnel.example.dev/api/auth/saml/metadata/org-1"
        assert urls["metadataUrl"] == urls["entityId"]
        assert urls["loginUrl"] == "https://tunnel.example.dev/api/auth/saml/login/org-1"

    def test_deployed_backend_ignores_ngrok(self, monkeypatch):
        monkeypatch.setenv("NGROK_URL", "https://tunnel.example.dev")
        monkeypatch.setenv("NEXT_PUBLIC_BACKEND_URL", "https://api.example.com")
        assert sso.public_backend_url() == "https://api.example.com"

    def test_localhost_without_ngrok_stays_local(self, monkeypatch):
        monkeypatch.delenv("NGROK_URL", raising=False)
        monkeypatch.setenv("NEXT_PUBLIC_BACKEND_URL", "http://localhost:5080")
        assert sso.public_backend_url() == "http://localhost:5080"
