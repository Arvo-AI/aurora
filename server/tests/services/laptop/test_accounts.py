"""Claiming an unclaimed org: which way it goes, and what it may remove.

A person whose own org holds nothing joins the unclaimed org and their org is
removed. That removal deletes everything in the org, so the test for "holds
nothing" is the one thing standing between a claim and a person's data.
"""

import contextlib

import pytest

from services.laptop import accounts, store


class Cursor:
    """Answers the statements `_holds_nothing` sends, and records them."""

    def __init__(self, *, members=1, tables=(), rows_in=(), unreadable=()):
        self.members = members
        self.tables = list(tables)
        self.rows_in = set(rows_in)
        self.unreadable = set(unreadable)
        self.statements = []
        self._answer = None

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        if text.startswith("SELECT COUNT(*) FROM users"):
            self._answer = [(self.members,)]
        elif "information_schema.columns" in text:
            self._answer = [(name,) for name in self.tables]
        elif text.startswith("SELECT EXISTS"):
            table = text.split('"')[1]
            if table in self.unreadable:
                raise RuntimeError("permission denied for table %s" % table)
            self._answer = [(table in self.rows_in,)]
        else:
            self._answer = []

    def fetchone(self):
        return self._answer[0] if self._answer else None

    def fetchall(self):
        return list(self._answer or [])

    def looked_at(self):
        return [s.split('"')[1] for s in self.statements if s.startswith("SELECT EXISTS")]


SCHEMA = [
    "audit_log", "chat_sessions", "detection_checks", "incidents", "knowledge_base_documents",
    "laptop_installs", "org_command_policies", "org_invitations", "org_tool_permissions",
    "postmortems", "user_connections", "user_preferences", "user_tokens", "users",
]


def test_an_org_with_only_what_sign_up_writes_holds_nothing():
    cursor = Cursor(tables=SCHEMA, rows_in={
        "users", "user_preferences", "audit_log", "org_command_policies", "org_tool_permissions",
    })
    assert accounts._holds_nothing(cursor, "org-1", "user-1") is True
    # Every other table was looked at, not a chosen few.
    assert cursor.looked_at() == [t for t in SCHEMA if t not in accounts._NOT_USE]


@pytest.mark.parametrize("table", [
    # The five the first version looked at, and four of the many it did not.
    "incidents", "user_tokens", "user_connections", "laptop_installs", "detection_checks",
    "chat_sessions", "knowledge_base_documents", "postmortems", "org_invitations",
])
def test_an_org_with_a_row_anywhere_else_is_in_use(table):
    cursor = Cursor(tables=SCHEMA, rows_in={"users", "audit_log", table})
    assert accounts._holds_nothing(cursor, "org-1", "user-1") is False


def test_a_table_added_later_is_looked_at_without_being_listed():
    cursor = Cursor(tables=SCHEMA + ["something_new"], rows_in={"something_new"})
    assert accounts._holds_nothing(cursor, "org-1", "user-1") is False


def test_a_table_that_cannot_be_read_counts_as_in_use():
    cursor = Cursor(tables=SCHEMA, unreadable={"chat_sessions"})
    assert accounts._holds_nothing(cursor, "org-1", "user-1") is False
    # The failed statement is undone, so the transaction the claim runs in is still usable.
    assert "ROLLBACK TO SAVEPOINT laptop_holds_nothing" in cursor.statements


def test_an_org_with_other_members_or_an_unreadable_schema_is_in_use():
    assert accounts._holds_nothing(Cursor(members=2, tables=SCHEMA), "org-1", "user-1") is False
    assert accounts._holds_nothing(Cursor(members=0, tables=SCHEMA), "org-1", "user-1") is False
    assert accounts._holds_nothing(Cursor(tables=[]), "org-1", "user-1") is False
    assert accounts._holds_nothing(Cursor(tables=['bad"name']), "org-1", "user-1") is False


def test_the_check_is_scoped_to_the_org_before_any_table_is_read():
    cursor = Cursor(tables=SCHEMA)
    accounts._holds_nothing(cursor, "org-1", "user-1")
    scoped = next(i for i, s in enumerate(cursor.statements) if "set_config('myapp.current_org_id'" in s)
    first_read = next(i for i, s in enumerate(cursor.statements) if s.startswith("SELECT EXISTS"))
    assert scoped < first_read


# ---- claim(): which way it goes ----


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0

    def cursor(self):
        return contextlib.nullcontext(self._cursor)

    def commit(self):
        self.commits += 1


class _UserCursor:
    """Answers the one statement claim() itself sends: the person's current org."""

    def __init__(self, org):
        self.org = org

    def execute(self, sql, params=None):
        pass

    def fetchone(self):
        return self.org


@pytest.fixture
def claiming(monkeypatch):
    """claim() with the database, the two moves and the follow-up work replaced."""
    state = {
        "user_org": ("own-org",), "empty": False, "taken": ("unclaimed-org", "placeholder", None),
        "calls": [], "released": [], "mapped": [], "fail": None, "may_claim": True, "taken_for": [],
        "first_user_of": None,
    }

    @contextlib.contextmanager
    def connection():
        yield _Connection(_UserCursor(state["user_org"]))

    monkeypatch.setattr(accounts.db_pool, "get_admin_connection", connection, raising=False)
    def take(cur, code, user):
        state["taken_for"].append(user)
        return state["taken"]

    monkeypatch.setattr(accounts, "_take_claim", take)
    monkeypatch.setattr(accounts, "_may_claim", lambda user: state["may_claim"])
    monkeypatch.setattr(accounts, "unclaimed_of", lambda user: state["first_user_of"])
    monkeypatch.setattr(accounts, "_release_claim", lambda org: state["released"].append(org))
    monkeypatch.setattr(accounts, "_holds_nothing", lambda cur, org, user: state["empty"])

    def join(cur, user, own, unclaimed, placeholder):
        state["calls"].append(("join", own, unclaimed))
        if state["fail"]:
            raise state["fail"]
        return "joined"

    def move(cur, user, own, unclaimed, placeholder):
        state["calls"].append(("move", own, unclaimed))
        if state["fail"]:
            raise state["fail"]
        return "moved"

    monkeypatch.setattr(accounts, "_join_unclaimed", join)
    monkeypatch.setattr(accounts, "_move_laptops", move)

    import sys
    import types

    from services.laptop import onboarding
    monkeypatch.setattr(onboarding, "want_mapping", lambda user, org: state["mapped"].append((user, org)))
    roles = types.SimpleNamespace(
        assign_role_to_user=lambda *a: state["calls"].append(("role", a)),
        get_user_roles_in_org=lambda *a: [],
        remove_role_from_user=lambda *a: None,
    )
    monkeypatch.setitem(sys.modules, "utils.auth.enforcer", roles)
    monkeypatch.setattr(store, "_resolve_cache", {}, raising=False)
    return state


def test_an_org_that_is_in_use_is_kept_and_the_laptops_move_into_it(claiming):
    claiming["empty"] = False
    result = accounts.claim("user-1", "code")
    assert result == {"outcome": "moved", "org_id": "own-org"}
    assert claiming["calls"] == [("move", "own-org", "unclaimed-org")]
    assert claiming["mapped"] == [("user-1", "own-org")]
    assert claiming["released"] == []


def test_an_org_that_holds_nothing_is_left_for_the_unclaimed_one(claiming):
    claiming["empty"] = True
    result = accounts.claim("user-1", "code")
    assert result == {"outcome": "joined", "org_id": "unclaimed-org"}
    assert claiming["calls"][0] == ("join", "own-org", "unclaimed-org")
    assert ("role", ("user-1", "admin", "unclaimed-org")) in claiming["calls"]


def test_a_person_with_no_org_joins_the_unclaimed_one(claiming):
    claiming["user_org"] = (None,)
    assert accounts.claim("user-1", "code")["outcome"] == "joined"
    assert claiming["calls"][0] == ("join", None, "unclaimed-org")


def test_claiming_twice_changes_nothing_the_second_time(claiming):
    claiming["user_org"] = ("unclaimed-org",)
    assert accounts.claim("user-1", "code") == {"outcome": "already", "org_id": "unclaimed-org"}
    assert claiming["calls"] == []


def test_a_claim_that_fails_half_way_is_released_for_another_try(claiming):
    claiming["fail"] = RuntimeError("database went away")
    with pytest.raises(accounts.ClaimError) as raised:
        accounts.claim("user-1", "code")
    assert raised.value.status == 500
    assert claiming["released"] == ["unclaimed-org"]


def test_a_person_who_no_longer_exists_cannot_claim(claiming):
    claiming["user_org"] = None
    with pytest.raises(accounts.ClaimError) as raised:
        accounts.claim("user-1", "code")
    assert raised.value.status == 404
    assert claiming["released"] == ["unclaimed-org"]


def test_a_link_that_is_wrong_or_already_used_is_refused_before_anything_moves(claiming):
    claiming["taken"] = (None, "", accounts.ClaimError("This laptop has already been claimed.", 409))
    with pytest.raises(accounts.ClaimError) as raised:
        accounts.claim("user-2", "code")
    assert raised.value.status == 409
    assert claiming["calls"] == []
    for bad in ("", "   ", "x" * 129):
        with pytest.raises(accounts.ClaimError) as raised:
            accounts.claim("user-1", bad)
        assert raised.value.status == 404


def test_someone_who_cannot_add_connectors_cannot_claim_and_the_link_is_left_alone(claiming):
    """A laptop is a connector. The refusal comes before the link is used up, so
    the person it was meant for can still open it."""
    claiming["may_claim"] = False
    with pytest.raises(accounts.ClaimError) as raised:
        accounts.claim("viewer-1", "code")
    assert raised.value.status == 403
    assert "connectors" in str(raised.value)
    assert claiming["taken_for"] == [] and claiming["calls"] == [] and claiming["released"] == []


# ---- who may claim, and how long a link lasts ----


def _as_member_of(monkeypatch, org, allowed):
    import sys
    import types

    asked = []

    @contextlib.contextmanager
    def connection():
        yield _Connection(_UserCursor(org))

    def enforce(user_id, org_id, resource, action):
        asked.append((user_id, org_id, resource, action))
        return allowed

    monkeypatch.setattr(accounts.db_pool, "get_admin_connection", connection, raising=False)
    monkeypatch.setitem(sys.modules, "utils.auth.enforcer", types.SimpleNamespace(enforce_with_reload=enforce))
    return asked


def test_claiming_takes_what_adding_a_connector_takes(monkeypatch):
    asked = _as_member_of(monkeypatch, ("org-1",), allowed=True)
    assert accounts._may_claim("editor-1") is True
    assert asked == [("editor-1", "org-1", "connectors", "write")]
    _as_member_of(monkeypatch, ("org-1",), allowed=False)
    assert accounts._may_claim("viewer-1") is False


@pytest.mark.parametrize("org", [(None,), None])
def test_a_person_in_no_org_needs_nobodys_permission(monkeypatch, org):
    asked = _as_member_of(monkeypatch, org, allowed=False)
    assert accounts._may_claim("newcomer") is True
    assert asked == []


class _ClaimCursor:
    """One row of laptop_claims, as _take_claim reads it."""

    def __init__(self, row):
        self.row, self.statements = row, []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))

    def fetchone(self):
        return self.row


def test_a_link_past_its_hour_is_refused_and_says_how_to_get_another():
    cursor = _ClaimCursor(("unclaimed-org", "placeholder", None, None, True))
    org, _placeholder, refusal = accounts._take_claim(cursor, "code", "user-1")
    assert org is None and refusal.status == 410
    assert "aurora claim" in str(refusal)
    assert not any(s.startswith("UPDATE") for s in cursor.statements)
    # The expiry is read with the row, in the database's own time.
    assert "(code_expires_at IS NULL OR code_expires_at < NOW())" in cursor.statements[0]


def test_a_link_in_its_hour_is_taken():
    cursor = _ClaimCursor(("unclaimed-org", "placeholder", None, None, False))
    assert accounts._take_claim(cursor, "code", "user-1") == ("unclaimed-org", "placeholder", None)
    assert any(s.startswith("UPDATE laptop_claims SET claimed_at") for s in cursor.statements)


def test_the_person_who_claimed_can_open_their_old_link_again():
    """It finishes a claim that was cut short; the link's hour is not what stops it."""
    from datetime import datetime, timezone

    claimed_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cursor = _ClaimCursor(("unclaimed-org", "placeholder", claimed_at, "user-1", True))
    assert accounts._take_claim(cursor, "code", "user-1")[2] is None
    cursor = _ClaimCursor(("unclaimed-org", "placeholder", claimed_at, "user-1", True))
    assert accounts._take_claim(cursor, "code", "someone-else")[2].status == 409


def test_a_new_link_replaces_the_one_before_it(monkeypatch):
    from datetime import datetime, timezone

    written = []

    class Cursor:
        row = (datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc),)

        def execute(self, sql, params=None):
            written.append((" ".join(sql.split()), params))

        def fetchone(self):
            return self.row

    @contextlib.contextmanager
    def connection():
        yield _Connection(Cursor())

    monkeypatch.setattr(accounts.db_pool, "get_admin_connection", connection, raising=False)
    monkeypatch.setattr(accounts, "frontend_url", lambda: "http://app")
    link = accounts.new_claim_link("unclaimed-org")
    code = link["claim_url"].split("code=")[1]
    assert link["claim_link_expires_at"] == "2026-12-02T13:00:00+00:00"
    sql, params = written[0]
    # Only the hash is stored, the old one is overwritten, and a claimed org gets no link.
    assert sql.startswith("UPDATE laptop_claims SET code_hash = %s, code_expires_at = NOW() + %s * INTERVAL '1 minute'")
    assert "WHERE org_id = %s AND claimed_at IS NULL" in sql
    assert params == (accounts.hash_code(code), accounts.CLAIM_LINK_MINUTES, "unclaimed-org")
    assert code not in params

    Cursor.row = None
    assert accounts.new_claim_link("claimed-org") is None


# ---------------------------------------------------------------------------
# What a laptop saved while nobody owned it goes to the person who claims it
# ---------------------------------------------------------------------------


def test_the_checks_a_laptop_saved_go_to_the_person_who_claims_it(monkeypatch):
    """A check runs as its creator and a laptop runs commands for its owner only,
    so the checks must not stay with the placeholder user."""
    import sys
    import types

    statements = []

    class Cursor:
        def execute(self, sql, params=()):
            statements.append((" ".join(sql.split()), params))

        def fetchone(self):
            return None

    monkeypatch.setitem(sys.modules, "routes.org_routes",
                        types.SimpleNamespace(_transfer_user_to_org=lambda *a: None))
    assert accounts._join_unclaimed(Cursor(), "claimer", None, "unclaimed-org", "placeholder") == "joined"

    written = [s for s in statements if s[0].startswith("UPDATE")]
    assert written == [
        # The placeholder leaves the workspace: a claim link may have signed someone in as it.
        ("UPDATE users SET org_id = NULL WHERE id = %s", ("placeholder",)),
        ("UPDATE laptop_installs SET user_id = %s WHERE org_id = %s", ("claimer", "unclaimed-org")),
        ("UPDATE detection_checks SET created_by = %s WHERE org_id = %s AND created_by = %s",
         ("claimer", "unclaimed-org", "placeholder")),
    ]
    # The last two are written inside the unclaimed org: the tables are row-level secured.
    scoped = [i for i, s in enumerate(statements) if "set_config('myapp.current_org_id'" in s[0]
              and s[1] == ("unclaimed-org",)]
    assert scoped and scoped[-1] < statements.index(written[1])


# ---- the link that signs someone in, and keeping the workspace ----


class _Script:
    """A cursor that answers each SELECT with the next row it was given."""

    def __init__(self, *rows):
        self.rows, self.statements, self.params = list(rows), [], []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))
        self.params.append(params)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def wrote(self, start):
        return [s for s in self.statements if s.startswith(start)]


@pytest.fixture
def database(monkeypatch):
    """accounts with one scripted cursor behind every connection it opens."""
    def use(*rows):
        cursor = _Script(*rows)

        @contextlib.contextmanager
        def connection():
            yield _Connection(cursor)

        monkeypatch.setattr(accounts.db_pool, "get_admin_connection", connection, raising=False)
        return cursor

    monkeypatch.setattr(accounts, "mint_handoff", lambda cur, user: "one-time-for-%s" % user)
    monkeypatch.setattr(store, "_resolve_cache", {}, raising=False)
    return use


def test_a_link_signs_in_the_workspaces_first_user_and_is_used_up(database):
    cursor = database(("unclaimed-org", "placeholder", None, False))
    assert accounts.enter("code") == "one-time-for-placeholder"
    assert "FOR UPDATE" in cursor.statements[0]
    # Used up in the same transaction, in the database's own time.
    assert cursor.wrote("UPDATE laptop_claims SET code_expires_at = NOW() - INTERVAL")
    assert cursor.params[1] == ("unclaimed-org",)


@pytest.mark.parametrize("row,status", [
    (None, 404),
    (("unclaimed-org", "placeholder", "2026-12-01", False), 409),  # belongs to an account already
    (("unclaimed-org", "placeholder", None, True), 410),           # the link's hour is over
])
def test_a_link_that_is_wrong_claimed_or_past_its_hour_signs_nobody_in(database, row, status):
    cursor = database(row)
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.enter("code")
    assert refused.value.status == status
    assert not cursor.wrote("UPDATE")


@pytest.mark.parametrize("code", ["", "   ", None, "x" * 129])
def test_a_code_that_cannot_be_one_never_reaches_the_database(monkeypatch, code):
    def no_connection():
        raise AssertionError("the database was asked")

    monkeypatch.setattr(accounts.db_pool, "get_admin_connection", no_connection, raising=False)
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.enter(code)
    assert refused.value.status == 404


def test_the_first_user_of_an_unkept_workspace_is_told_when_it_stops(database):
    from datetime import datetime, timezone

    database(("unclaimed-org", datetime(2026, 12, 5, tzinfo=timezone.utc)))
    assert accounts.unclaimed_of("placeholder") == {"org_id": "unclaimed-org", "stops_at": "2026-12-05T00:00:00+00:00"}
    database()
    assert accounts.unclaimed_of("anyone-else") is None


def test_the_first_user_cannot_claim_and_the_link_is_left_alone(claiming):
    claiming["first_user_of"] = {"org_id": "unclaimed-org", "stops_at": None}
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.claim("placeholder", "code")
    assert refused.value.status == 409
    assert claiming["taken_for"] == [] and claiming["calls"] == []


@pytest.mark.parametrize("email,password,words", [
    ("", "long enough", "email"),
    ("no-at-sign", "long enough", "email"),
    ("two@@example.com", "long enough", "email"),
    ("@example.com", "long enough", "email"),
    ("me@example", "long enough", "email"),
    ("me@.com", "long enough", "email"),
    ("me@example.", "long enough", "email"),
    ("me too@example.com", "long enough", "email"),
    ("me@exam ple.com", "long enough", "email"),
    ("someone@unclaimed.aurora.invalid", "long enough", "email"),
    (["a@example.com"], "long enough", "email"),
    ("me@example.com", "short", "8 characters"),
    ("me@example.com", None, "8 characters"),
    ("me@example.com", "x" * 73, "72 bytes"),
])
def test_an_email_or_password_that_will_not_do_changes_nothing(monkeypatch, email, password, words):
    def no_connection():
        raise AssertionError("the database was asked")

    monkeypatch.setattr(accounts.db_pool, "get_admin_connection", no_connection, raising=False)
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.keep("placeholder", email, password)
    assert refused.value.status == 400 and words in str(refused.value)
    # What the routes send back is the sentence itself.
    assert refused.value.message == str(refused.value)


def test_the_email_check_is_the_one_the_pattern_it_replaced_made():
    import re

    before = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
    cases = [
        "me@example.com", "first.last@sub.example.co", "a@b.c", "me+tag@example.com", "me@a.b.c.d",
        "", "me", "@", "me@", "@example.com", "me@example", "me@.com", "me@example.", "me@..", "me@.",
        "me@@example.com", "me@exa@mple.com", "me too@example.com", "me@exam ple.com", "me@example.com\n",
        "\tme@example.com", "me@example.com ", "!@" + "!." * 60,
    ]
    for case in cases:
        assert accounts._is_email(case) is bool(before.match(case)), case
    assert accounts._is_email("me@example.com") and not accounts._is_email("me@example")


def test_keeping_gives_the_first_user_an_email_and_ends_the_countdown(database, monkeypatch):
    import sys
    import types

    verified = []
    monkeypatch.setitem(sys.modules, "routes.auth_routes", types.SimpleNamespace(
        send_verification_email=lambda user, email: verified.append((user, email))))
    monkeypatch.setattr(accounts, "_state_cache", {"unclaimed-org": "stale"})
    cursor = database(("unclaimed-org",), None)  # the claim row, then nobody else with that email

    result = accounts.keep("placeholder", "  Me@Example.com ", "correct horse")

    assert result == {"outcome": "kept", "org_id": "unclaimed-org", "email": "me@example.com"}
    update = next(i for i, s in enumerate(cursor.statements) if s.startswith("UPDATE users SET email"))
    saved_email, saved_hash, _, saved_name, saved_for = cursor.params[update]
    assert (saved_email, saved_name, saved_for) == ("me@example.com", "me", "placeholder")
    # The password is stored hashed, and the address starts unverified like any new account's.
    assert saved_hash != "correct horse" and saved_hash.startswith("$2")
    assert "email_verified = FALSE" in cursor.statements[update]
    assert cursor.wrote("UPDATE laptop_claims SET claimed_at = NOW(), claimed_by")
    assert cursor.wrote("UPDATE organizations SET name = REPLACE(name, 'Unclaimed laptop ', 'Workspace ')")
    assert verified == [("placeholder", "me@example.com")]
    assert "unclaimed-org" not in accounts._state_cache


def test_an_email_that_already_has_an_account_is_refused_and_says_what_to_do(database):
    cursor = database(("unclaimed-org",), (1,))
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.keep("placeholder", "taken@example.com", "long enough")
    assert refused.value.status == 409 and "aurora claim" in str(refused.value)
    assert not cursor.wrote("UPDATE")


def test_only_the_first_user_of_an_unkept_workspace_can_keep_it(database):
    cursor = database(None)
    with pytest.raises(accounts.ClaimError) as refused:
        accounts.keep("someone-with-an-account", "me@example.com", "long enough")
    assert refused.value.status == 409
    assert "placeholder_user_id = %s AND claimed_at IS NULL FOR UPDATE" in cursor.statements[0]
    assert not cursor.wrote("UPDATE")


def test_the_first_user_leaves_the_workspace_when_someone_else_joins_it(monkeypatch):
    import sys
    import types

    cursor = _Script(("My org", "my-org"))
    monkeypatch.setitem(sys.modules, "routes.org_routes", types.SimpleNamespace(
        _transfer_user_to_org=lambda *args: None))
    assert accounts._join_unclaimed(cursor, "user-1", "own-org", "unclaimed-org", "placeholder") == "joined"
    left = cursor.statements.index("UPDATE users SET org_id = NULL WHERE id = %s")
    assert cursor.params[left] == ("placeholder",)
