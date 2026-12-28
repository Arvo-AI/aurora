"""What Aurora reads out of a SCIM request (utils/auth/scim_users.py).

The request shapes are the ones Microsoft Entra sends; the no-path patch is
the form Okta and others use.
"""

from __future__ import annotations

import datetime as dt

import pytest

from utils.auth import scim_users as scim

BASE = "https://aurora.example.com/scim/v2"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def _patch(*operations):
    return {"schemas": [PATCH], "Operations": list(operations)}


class TestFilter:
    def test_entra_lookup_by_user_name(self):
        assert scim.parse_filter('userName eq "Ada@Example.com"') == ("username", "Ada@Example.com")

    def test_external_id_and_any_case_of_the_attribute(self):
        assert scim.parse_filter('EXTERNALID EQ "abc-1"') == ("externalid", "abc-1")

    def test_escaped_quote_in_the_value(self):
        assert scim.parse_filter(r'userName eq "o\"brien@example.com"') == ("username", 'o"brien@example.com')

    @pytest.mark.parametrize("absent", [None, "", "   "])
    def test_no_filter_lists_everyone(self, absent):
        assert scim.parse_filter(absent) is None

    @pytest.mark.parametrize("text", [
        'userName co "ada"',
        'emails.value eq "ada@example.com"',
        'userName eq "a" or userName pr',
        'userName eq "a" and externalId eq "b"',
        "userName eq ada",
    ])
    def test_anything_else_is_refused_not_treated_as_no_filter(self, text):
        # Falling back to "no filter" would answer a lookup with every user.
        with pytest.raises(scim.ScimError) as refused:
            scim.parse_filter(text)
        assert (refused.value.status, refused.value.scim_type) == (400, "invalidFilter")


class TestPageBounds:
    def test_defaults(self):
        assert scim.page_bounds(None, None) == (1, scim.DEFAULT_PAGE)

    def test_out_of_range_values_are_clamped(self):
        assert scim.page_bounds("0", "100000") == (1, scim.MAX_PAGE)
        assert scim.page_bounds("-3", "-1") == (1, 0)
        # Further out than the database can count: an empty page, not an error.
        assert scim.page_bounds("99999999999999999999", "1") == (2**31, 1)

    def test_not_a_number_falls_back(self):
        assert scim.page_bounds("x", "y") == (1, scim.DEFAULT_PAGE)


class TestParseUser:
    def test_entra_create_body(self):
        attrs = scim.parse_user({
            "schemas": [scim.USER_SCHEMA, "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"],
            "externalId": "ada.l",
            "userName": "ada@corp.example.com",
            "active": True,
            "displayName": "Ada Lovelace",
            "emails": [{"primary": True, "type": "work", "value": "ada.lovelace@example.com"}],
            "name": {"formatted": "Ada Lovelace", "familyName": "Lovelace", "givenName": "Ada"},
            "title": "Engineer",
            "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User": {"department": "R&D"},
        })
        assert attrs == {
            "external_id": "ada.l", "user_name": "ada@corp.example.com", "active": True,
            "display": "Ada Lovelace", "email": "ada.lovelace@example.com",
            "formatted": "Ada Lovelace", "family": "Lovelace", "given": "Ada",
        }

    def test_work_email_is_preferred_over_the_first(self):
        attrs = scim.parse_user({"userName": "a@example.com", "emails": [
            {"type": "home", "value": "home@example.net"},
            {"type": "work", "value": "work@example.com"},
        ]})
        assert attrs["email"] == "work@example.com"

    def test_no_emails_leaves_the_email_to_the_user_name(self):
        assert "email" not in scim.parse_user({"userName": "a@example.com", "emails": []})

    @pytest.mark.parametrize("body", [None, [], "x", {}, {"userName": ""}, {"userName": "   "}])
    def test_a_body_without_a_user_name_is_refused(self, body):
        with pytest.raises(scim.ScimError) as refused:
            scim.parse_user(body)
        assert refused.value.status == 400

    def test_a_user_name_that_is_not_text_is_refused(self):
        with pytest.raises(scim.ScimError):
            scim.parse_user({"userName": {"$ne": ""}})


class TestParsePatch:
    def test_entra_deactivation_sends_the_string_false(self):
        assert scim.parse_patch(_patch({"op": "Replace", "path": "active", "value": "False"})) == {"active": False}

    def test_compliant_deactivation_sends_a_boolean(self):
        assert scim.parse_patch(_patch({"op": "replace", "path": "active", "value": False})) == {"active": False}

    def test_patch_without_a_path(self):
        assert scim.parse_patch(_patch({"op": "replace", "value": {"active": False}})) == {"active": False}

    def test_entra_attribute_update(self):
        changes = scim.parse_patch(_patch(
            {"op": "Replace", "path": "userName", "value": "ada.king@example.com"},
            {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "ada.king@example.com"},
            {"op": "Add", "path": "name.familyName", "value": "King"},
            {"op": "Replace", "path": "displayName", "value": "Ada King"},
            {"op": "Add", "path": "externalId", "value": "ada.k"},
        ))
        assert changes == {
            "user_name": "ada.king@example.com", "email": "ada.king@example.com",
            "family": "King", "display": "Ada King", "external_id": "ada.k",
        }

    def test_attributes_aurora_does_not_keep_are_ignored(self):
        changes = scim.parse_patch(_patch(
            {"op": "Add", "path": "title", "value": "Engineer"},
            {"op": "Add", "path": 'phoneNumbers[type eq "mobile"].value', "value": "555"},
            {"op": "Add", "path": 'emails[type eq "home"].value', "value": "home@example.net"},
            {"op": "Add", "path": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager", "value": "x"},
            {"op": "Remove", "path": "title"},
        ))
        assert changes == {}

    def test_a_path_with_the_core_schema_in_front(self):
        path = "urn:ietf:params:scim:schemas:core:2.0:User:active"
        assert scim.parse_patch(_patch({"op": "replace", "path": path, "value": True})) == {"active": True}

    def test_removing_the_external_id_clears_it(self):
        assert scim.parse_patch(_patch({"op": "remove", "path": "externalId"})) == {"external_id": None}

    @pytest.mark.parametrize("value", ["no", 0, 1, None, [], {"value": False}])
    def test_active_must_be_true_or_false(self, value):
        # A value read loosely could turn a deactivation into "leave active".
        body = _patch({"op": "replace", "path": "active", "value": value})
        with pytest.raises(scim.ScimError) as refused:
            scim.parse_patch(body)
        assert refused.value.status == 400

    @pytest.mark.parametrize("body", [
        None, {}, {"Operations": []}, {"Operations": "x"}, {"Operations": ["x"]},
        {"Operations": [{"op": "move", "path": "active", "value": False}]},
        {"Operations": [{"op": "replace", "value": False}]},
    ])
    def test_a_malformed_patch_is_refused(self, body):
        with pytest.raises(scim.ScimError) as refused:
            scim.parse_patch(body)
        assert (refused.value.status, refused.value.scim_type) == (400, "invalidSyntax")


class TestResource:
    ROW = ("uid-1", "ada@example.com", "Ada Lovelace", "ada@corp.example.com", "ada.l",
           dt.datetime(2026, 12, 28, 10, 0, 0))

    def test_user_as_the_idp_sent_it(self):
        resource = scim.to_resource(self.ROW, BASE)
        assert resource == {
            "schemas": [scim.USER_SCHEMA],
            "id": "uid-1",
            "externalId": "ada.l",
            "userName": "ada@corp.example.com",
            "active": True,
            "displayName": "Ada Lovelace",
            "name": {"formatted": "Ada Lovelace"},
            "emails": [{"value": "ada@example.com", "type": "work", "primary": True}],
            "meta": {"resourceType": "User", "location": f"{BASE}/Users/uid-1",
                     "created": "2026-12-28T10:00:00Z"},
        }

    def test_a_member_who_was_never_provisioned_is_known_by_email(self):
        resource = scim.to_resource(("uid-2", "bo@example.com", None, None, None, None), BASE)
        assert resource["userName"] == "bo@example.com"
        assert "externalId" not in resource
        assert "displayName" not in resource

    def test_error_body(self):
        assert scim.error_body(409, "taken", "uniqueness") == {
            "schemas": [scim.ERROR_SCHEMA], "status": "409", "detail": "taken", "scimType": "uniqueness",
        }


class TestIsEmail:
    @pytest.mark.parametrize("text", ["a@b.co", "ada.lovelace@mail.example.com", "a@b..c"])
    def test_accepts_an_address(self, text):
        assert scim._is_email(text)

    @pytest.mark.parametrize("text", [
        "", "ada", "@example.com", "ada@", "ada@example", "ada@.com", "ada@example.",
        "a@b@c.com", "ada lovelace@example.com", "ada@exa mple.com",
    ])
    def test_refuses_anything_else(self, text):
        assert not scim._is_email(text)


def test_moving_to_another_organization_forgets_the_idps_names():
    # Kept, a userName set through one organization's token would be found by
    # the next organization's identity provider and linked to its own person.
    import re
    from pathlib import Path

    routes = Path(__file__).resolve().parents[2] / "routes"
    # Joining an organization (twice in org_routes) and setting up a new one.
    moves = [move for name in ("org_routes.py", "auth_routes.py")
             for move in re.findall(r'"UPDATE users SET org_id = %s[^"]*"', (routes / name).read_text())]
    # The fourth is registration: an account made a moment ago has no such names.
    assert len(moves) == 4
    assert [move for move in moves if "{FORGET_NAMES}" not in move] == ['"UPDATE users SET org_id = %s WHERE id = %s"']


def test_entries_that_are_not_addresses_are_passed_over():
    from utils.auth import scim_users

    emails = [None, "ada@example.com", {"type": "work"}, {"type": "work", "value": "  "},
              {"type": "work", "value": 7}, {"type": "other", "primary": True, "value": "ada@example.com"}]
    assert scim_users._work_email(emails) == "ada@example.com"
    assert scim_users._work_email([{"type": "home", "primary": True, "value": "ada@home.example"}]) is None
    assert scim_users._work_email([{"primary": True, "value": "ada@example.com"}]) == "ada@example.com"
    assert scim_users._work_email([{"type": "other", "value": "ada@example.com"}]) is None
