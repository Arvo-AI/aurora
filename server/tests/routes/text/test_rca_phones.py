"""The phone-number API: a number belongs to one person. Everyone manages their
own, an admin also sees and removes the organization's and can put a number on
a member's account, and a pending code is shown to the number's owner only."""

from datetime import datetime, timedelta

import pytest

from routes import rca_phones as routes
from utils.notifications import text_recipients as real_store

ORG = "org-1"
ALICE, BOB, ADMIN = "alice", "bob", "admin"
NUMBER = "+14155550123"
OTHER_NUMBER = "+14155550124"


class FakeStore:
    """The store's rules in memory: rows keyed by owner and number, scoped by organization."""

    ADDED, ALREADY_CONFIRMED, USER_LIMIT, ORG_LIMIT = (
        real_store.ADDED, real_store.ALREADY_CONFIRMED, real_store.USER_LIMIT, real_store.ORG_LIMIT,
    )

    def __init__(self):
        self.rows = []
        self.members = {
            ORG: [{"id": ALICE, "name": "Alice", "email": "alice@example.com"},
                  {"id": BOB, "name": None, "email": "bob@example.com"},
                  {"id": ADMIN, "name": "Ada Admin", "email": "ada@example.com"}],
            "org-2": [{"id": "mallory", "name": "Mallory", "email": "mallory@example.org"}],
        }
        self._next_id = 1
        self.timezones = {}

    valid_timezone = staticmethod(real_store.valid_timezone)

    def timezone_of(self, user_id, org_id):
        return self.timezones.get((user_id, org_id))

    def set_timezone(self, user_id, org_id, name, only_if_unset=False):
        if only_if_unset and (user_id, org_id) in self.timezones:
            return False
        self.timezones[(user_id, org_id)] = name
        return True

    def _names(self, user_id):
        for members in self.members.values():
            for member in members:
                if member["id"] == user_id:
                    return member["name"], member["email"]
        return None, None

    def list_numbers(self, org_id, user_id, everyone):
        out = []
        for row in self.rows:
            if row["org_id"] != org_id or not (everyone or row["owner_id"] == user_id):
                continue
            name, email = self._names(row["owner_id"])
            adder_name, adder_email = self._names(row["added_by"])
            out.append({**row, "owner_name": name, "owner_email": email, "added_by_name": adder_name or adder_email})
        return out

    def org_members(self, org_id):
        return self.members.get(org_id, [])

    def add_number(self, org_id, owner_id, added_by, phone, code, expires_at, consented, user_limit, org_limit):
        existing = next((r for r in self.rows if r["owner_id"] == owner_id and r["org_id"] == org_id and r["phone"] == phone), None)
        if existing and existing["is_verified"]:
            return self.ALREADY_CONFIRMED
        if existing:
            existing.update(code=code, code_expires_at=expires_at)
            return self.ADDED
        in_org = [r for r in self.rows if r["org_id"] == org_id]
        if len([r for r in in_org if r["owner_id"] == owner_id]) >= user_limit:
            return self.USER_LIMIT
        if len(in_org) >= org_limit:
            return self.ORG_LIMIT
        self.rows.append({
            "id": self._next_id, "org_id": org_id, "owner_id": owner_id, "added_by": added_by, "phone": phone,
            "is_verified": False, "is_enabled": True, "created_at": datetime.now(), "verified_at": None,
            "code": code, "code_expires_at": expires_at, "consented": consented,
        })
        self._next_id += 1
        return self.ADDED

    def _find(self, phone_id, org_id, owner_id):
        return next(
            (r for r in self.rows
             if r["id"] == phone_id and r["org_id"] == org_id and (owner_id is None or r["owner_id"] == owner_id)),
            None,
        )

    def new_code(self, phone_id, org_id, owner_id, code, expires_at):
        row = self._find(phone_id, org_id, owner_id)
        if not row or row["is_verified"]:
            return None
        row.update(code=code, code_expires_at=expires_at)
        return row["phone"]

    def switch(self, phone_id, org_id, is_enabled, owner_id=None):
        row = self._find(phone_id, org_id, owner_id)
        if not row or not row["is_verified"]:
            return False
        row["is_enabled"] = is_enabled
        return True

    def remove(self, phone_id, org_id, owner_id=None):
        row = self._find(phone_id, org_id, owner_id)
        if not row:
            return False
        self.rows.remove(row)
        return True

    def confirm(self, phone_id):
        row = next(r for r in self.rows if r["id"] == phone_id)
        row.update(is_verified=True, code=None, code_expires_at=None, verified_at=datetime.now())


@pytest.fixture
def api(monkeypatch):
    """The routes over an in-memory store, with a caller that each test picks."""
    store = FakeStore()
    caller = {"user_id": ALICE, "org_id": ORG, "roles": {ALICE: "viewer", BOB: "viewer", ADMIN: "admin", "mallory": "admin"}}
    audits = []

    def enforce(user_id, org_id, resource, action):
        assert resource == "rca_phones"
        # Every role reads and writes its own numbers; only an admin manages other people's.
        return action in ("read", "write") or caller["roles"].get(user_id) == "admin"

    # Another test module reloads Flask while tests are collected, so the copy
    # the RBAC wrapper and the routes were imported with may not be the current
    # one. Everything here is pointed at one copy: the wrapper's own globals
    # (the module object may be stale too), the route module, and the app.
    import flask

    rbac_globals = routes.list_rca_phones.__globals__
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
    monkeypatch.setattr(routes, "_can_manage", lambda user_id, org_id: enforce(user_id, org_id, "rca_phones", "manage"))
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "is_text_configured", lambda: True)
    monkeypatch.setattr(routes, "aurora_number", lambda: "+19495550100")
    monkeypatch.setattr(routes, "record_audit_event", lambda *args: audits.append(args))

    app = flask.Flask(__name__)
    for rule, view, method in (
        ("/api/rca-phones", routes.list_rca_phones, "GET"),
        ("/api/rca-phones/add", routes.add_rca_phone, "POST"),
        ("/api/rca-phones/timezone", routes.set_my_timezone, "POST"),
        ("/api/rca-phones/<int:phone_id>/code", routes.new_code, "POST"),
        ("/api/rca-phones/<int:phone_id>/toggle", routes.toggle_rca_phone, "POST"),
        ("/api/rca-phones/<int:phone_id>", routes.remove_rca_phone, "DELETE"),
    ):
        app.add_url_rule(rule, view_func=view, methods=[method])
    client = app.test_client()

    def as_user(user_id, org_id=ORG):
        caller.update(user_id=user_id, org_id=org_id)
        return client

    return type("Api", (), {"store": store, "as_user": staticmethod(as_user), "audits": audits})


def _add(client, phone=NUMBER, **body):
    return client.post("/api/rca-phones/add", json={"phone": phone, "consent": True, **body})


def _listed(client):
    return client.get("/api/rca-phones").get_json()


def _new_code(client, phone_id=1):
    return client.post("/api/rca-phones/%d/code" % phone_id)


def _toggle(client, on, phone_id=1):
    return client.post("/api/rca-phones/%d/toggle" % phone_id, json={"is_enabled": on}).status_code


def _remove(client, phone_id=1):
    return client.delete("/api/rca-phones/%d" % phone_id).status_code


def test_a_viewer_adds_their_own_number_and_is_shown_its_code(api):
    response = _add(api.as_user(ALICE))
    assert response.status_code == 200
    step = response.get_json()
    assert step["phone"] == NUMBER and len(step["code"]) == 6
    assert step["aurora_number"] == "+19495550100"
    row = api.store.rows[0]
    assert (row["owner_id"], row["added_by"], row["consented"]) == (ALICE, ALICE, True)
    listed = _listed(api.as_user(ALICE))
    assert [(p["phone"], p["is_mine"], p["confirm_code"]) for p in listed["phones"]] == [(NUMBER, True, step["code"])]
    assert listed["can_manage"] is False and listed["members"] == []


def test_your_own_number_needs_your_agreement(api):
    response = api.as_user(ALICE).post("/api/rca-phones/add", json={"phone": NUMBER})
    assert response.status_code == 400
    assert api.store.rows == []


def test_what_is_not_a_phone_number_is_refused(api):
    refused = _add(api.as_user(ALICE), phone="not a number")
    assert refused.status_code == 400


def test_a_member_sees_only_their_own_numbers(api):
    _add(api.as_user(ALICE))
    _add(api.as_user(BOB), phone=OTHER_NUMBER)
    assert [p["phone"] for p in _listed(api.as_user(ALICE))["phones"]] == [NUMBER]
    assert [p["phone"] for p in _listed(api.as_user(BOB))["phones"]] == [OTHER_NUMBER]


def test_an_admin_sees_every_number_and_whose_it_is_but_not_its_code(api):
    _add(api.as_user(ALICE))
    listed = _listed(api.as_user(ADMIN))
    assert listed["can_manage"] is True
    assert [(p["phone"], p["owner_name"], p["is_mine"], p["confirm_code"]) for p in listed["phones"]] == [
        (NUMBER, "Alice", False, None),
    ]
    # The drop-down: every member, by name, or by email when there is no name.
    assert listed["members"] == [
        {"id": ALICE, "name": "Alice"}, {"id": BOB, "name": "bob@example.com"}, {"id": ADMIN, "name": "Ada Admin"},
    ]


def test_an_admin_puts_a_number_on_a_members_account_and_only_that_member_sees_the_code(api):
    response = api.as_user(ADMIN).post("/api/rca-phones/add", json={"phone": NUMBER, "owner_user_id": BOB})
    assert response.status_code == 200
    body = response.get_json()
    # No code for the admin: a question from this number will run as Bob.
    assert body["code"] is None and body["owner_name"] == "bob@example.com"
    row = api.store.rows[0]
    assert (row["owner_id"], row["added_by"], row["consented"]) == (BOB, ADMIN, False)

    admin_view = _listed(api.as_user(ADMIN))["phones"][0]
    assert admin_view["confirm_code"] is None and admin_view["is_mine"] is False
    bob_view = _listed(api.as_user(BOB))["phones"][0]
    assert bob_view["is_mine"] is True and len(bob_view["confirm_code"]) == 6
    assert bob_view["added_by_name"] == "Ada Admin"
    # The audit entry says whose account the number went on.
    assert api.audits[-1][2] == "add_notification_phone" and api.audits[-1][5] == {"owner_user_id": BOB}


def test_only_an_admin_adds_a_number_for_someone_else(api):
    response = _add(api.as_user(ALICE), owner_user_id=BOB)
    assert response.status_code == 403
    assert api.store.rows == []


def test_a_number_cannot_be_put_on_someone_outside_the_organization(api):
    response = _add(api.as_user(ADMIN), owner_user_id="mallory")
    assert response.status_code == 400
    assert api.store.rows == []


def test_adding_a_waiting_number_again_gives_a_new_code_and_keeps_its_owner(api):
    first = _add(api.as_user(ALICE)).get_json()["code"]
    api.as_user(ADMIN).post("/api/rca-phones/add", json={"phone": NUMBER, "owner_user_id": ALICE})
    assert len(api.store.rows) == 1
    row = api.store.rows[0]
    # Still Alice's, still recorded as added by her, with a code of its own.
    assert (row["owner_id"], row["added_by"]) == (ALICE, ALICE)
    assert len(first) == 6 and len(row["code"]) == 6


def test_a_confirmed_number_is_not_added_twice_to_the_same_account(api):
    _add(api.as_user(ALICE))
    api.store.confirm(1)
    response = _add(api.as_user(ALICE))
    assert response.status_code == 400
    assert "already" in response.get_json()["error"]


def test_the_same_number_can_wait_on_two_accounts_and_in_two_organizations(api):
    """Typing a number in claims nothing: it cannot keep the number from its real
    owner, in this organization or another, and says nothing about who has it."""
    added = [_add(api.as_user(ALICE)), _add(api.as_user(BOB)), _add(api.as_user("mallory", "org-2"))]
    assert [response.status_code for response in added] == [200, 200, 200]
    assert len(api.store.rows) == 3


def test_an_account_and_an_organization_each_have_a_limit(api, monkeypatch):
    monkeypatch.setattr(routes, "MAX_PHONES_PER_USER", 2)
    monkeypatch.setattr(routes, "MAX_PHONES_PER_ORG", 3)
    within = [_add(api.as_user(ALICE), phone="+14155550001"), _add(api.as_user(ALICE), phone="+14155550002")]
    assert [response.status_code for response in within] == [200, 200]
    over = _add(api.as_user(ALICE), phone="+14155550003")
    assert over.status_code == 400 and "account" in over.get_json()["error"]
    third = _add(api.as_user(BOB), phone="+14155550004")
    assert third.status_code == 200
    full = _add(api.as_user(ADMIN), phone="+14155550005")
    assert full.status_code == 400 and "organization" in full.get_json()["error"]


def test_a_new_code_is_only_for_the_owner(api):
    _add(api.as_user(ALICE))
    not_theirs = [_new_code(api.as_user(ADMIN)).status_code, _new_code(api.as_user(BOB)).status_code]
    assert not_theirs == [404, 404]
    fresh = _new_code(api.as_user(ALICE))
    assert fresh.status_code == 200 and len(fresh.get_json()["code"]) == 6


def test_a_member_cannot_switch_off_or_remove_someone_elses_number(api):
    _add(api.as_user(ALICE))
    api.store.confirm(1)
    bob = api.as_user(BOB)
    refused = [_toggle(bob, False), _remove(bob)]
    assert refused == [404, 404]
    assert api.store.rows[0]["is_enabled"] is True


def test_the_owner_and_an_admin_can_switch_off_and_remove_a_number(api):
    _add(api.as_user(ALICE))
    api.store.confirm(1)
    switched_off = _toggle(api.as_user(ALICE), False)
    assert switched_off == 200
    assert api.store.rows[0]["is_enabled"] is False
    admin = api.as_user(ADMIN)
    by_admin = [_toggle(admin, True), _remove(admin)]
    assert by_admin == [200, 200]
    assert api.store.rows == []


def test_an_admin_of_another_organization_reaches_nothing_here(api):
    _add(api.as_user(ALICE))
    api.store.confirm(1)
    other = api.as_user("mallory", "org-2")
    assert _listed(other)["phones"] == []
    refused = [_toggle(other, False), _remove(other)]
    assert refused == [404, 404]
    assert len(api.store.rows) == 1


def test_an_expired_code_is_not_shown(api):
    _add(api.as_user(ALICE))
    api.store.rows[0]["code_expires_at"] = datetime.now() - timedelta(minutes=1)
    assert _listed(api.as_user(ALICE))["phones"][0]["confirm_code"] is None


def test_nothing_is_added_while_texting_is_not_set_up(api, monkeypatch):
    monkeypatch.setattr(routes, "is_text_configured", lambda: False)
    response = _add(api.as_user(ALICE))
    assert response.status_code == 400
    assert "not set up" in response.get_json()["error"]


def test_every_role_may_manage_its_own_number_and_only_admins_other_peoples():
    from utils.auth.enforcer import _DEFAULT_POLICIES

    assert ("viewer", "*", "rca_phones", "read") in _DEFAULT_POLICIES
    assert ("viewer", "*", "rca_phones", "write") in _DEFAULT_POLICIES
    managers = {role for role, _domain, resource, action in _DEFAULT_POLICIES
                if resource == "rca_phones" and action == "manage"}
    assert managers == {"admin"}


def test_the_blueprint_serves_the_five_routes_the_tests_drive():
    """The tests above attach the handlers to an app themselves; this pins the
    paths and methods the real blueprint registers them under."""
    source = __import__("pathlib").Path(routes.__file__).read_text()
    for rule, method in (
        ("'/api/rca-phones'", "GET"), ("'/api/rca-phones/add'", "POST"),
        ("'/api/rca-phones/<int:phone_id>/code'", "POST"), ("'/api/rca-phones/<int:phone_id>/toggle'", "POST"),
        ("'/api/rca-phones/<int:phone_id>'", "DELETE"),
    ):
        assert "@rca_phones_bp.route(%s, methods=['%s'])" % (rule, method) in source


def test_removing_a_member_removes_their_phone_numbers():
    """Both ways a member leaves delete their numbers. A left-behind row would
    keep a person's number in the database, out of every admin's sight, and
    count against the organization's limit for good."""
    from pathlib import Path

    routes_dir = Path(routes.__file__).resolve().parent
    # The members screen and SCIM remove through services/member_removal.py.
    for name in ("../services/member_removal.py", "admin_routes.py"):
        source = (routes_dir / name).read_text()
        deleted = source[source.index("for tbl in ("):]
        assert '"rca_notification_phones"' in deleted[:deleted.index("DELETE FROM {tbl}")], name


# ---------------------------------------------------------------------------
# A person's timezone: starts as the browser's of whoever added the number.
# ---------------------------------------------------------------------------


def _set_timezone(client, name):
    return client.post("/api/rca-phones/timezone", json={"timezone": name})


def test_adding_a_number_saves_the_browsers_timezone_as_the_owners(api):
    assert _listed(api.as_user(ALICE))["timezone"] is None
    assert _add(api.as_user(ALICE), timezone="America/Los_Angeles").status_code == 200
    assert _listed(api.as_user(ALICE))["timezone"] == "America/Los_Angeles"


def test_a_number_an_admin_adds_for_a_member_starts_on_the_admins_clock(api):
    assert _add(api.as_user(ADMIN), owner_user_id=BOB, timezone="America/Toronto").status_code == 200
    assert _listed(api.as_user(BOB))["timezone"] == "America/Toronto"
    # The admin's own account is not touched by it.
    assert _listed(api.as_user(ADMIN))["timezone"] is None


def test_a_timezone_the_person_chose_is_not_replaced_by_adding_a_number(api):
    assert _set_timezone(api.as_user(ALICE), "Europe/Paris").status_code == 200
    assert _add(api.as_user(ALICE), timezone="America/Los_Angeles").status_code == 200
    assert _add(api.as_user(ADMIN), phone=OTHER_NUMBER, owner_user_id=ALICE, timezone="Asia/Tokyo").status_code == 200
    assert _listed(api.as_user(ALICE))["timezone"] == "Europe/Paris"


def test_a_person_sets_their_own_timezone_and_nobody_elses(api):
    response = _set_timezone(api.as_user(BOB), "Asia/Tokyo")
    assert response.status_code == 200
    assert response.get_json()["timezone"] == "Asia/Tokyo"
    assert _listed(api.as_user(BOB))["timezone"] == "Asia/Tokyo"
    assert _listed(api.as_user(ALICE))["timezone"] is None


@pytest.mark.parametrize("name", [None, "", "Mars/Olympus_Mons", "../../etc/passwd", "America/Los_Angeles; DROP", "x" * 80, 5])
def test_a_timezone_this_server_does_not_know_is_refused(api, name):
    assert _set_timezone(api.as_user(ALICE), name).status_code == 400
    assert _listed(api.as_user(ALICE))["timezone"] is None


def test_an_unknown_timezone_does_not_stop_a_number_from_being_added(api):
    assert _add(api.as_user(ALICE), timezone="Mars/Olympus_Mons").status_code == 200
    listed = _listed(api.as_user(ALICE))
    assert [phone["phone"] for phone in listed["phones"]] == [NUMBER]
    assert listed["timezone"] is None


def test_a_timezone_that_cannot_be_saved_does_not_stop_a_number_from_being_added(api, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database is away")

    monkeypatch.setattr(api.store, "set_timezone", broken)
    assert _add(api.as_user(ALICE), timezone="America/Los_Angeles").status_code == 200
    assert [phone["phone"] for phone in _listed(api.as_user(ALICE))["phones"]] == [NUMBER]
