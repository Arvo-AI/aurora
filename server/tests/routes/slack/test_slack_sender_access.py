"""Slack @mentions run as the Aurora user behind the sender's email."""

import sys

import pytest

from routes.slack import slack_events_helpers
from routes.slack.slack_events_helpers import (
    SLACK_ALLOW_UNREGISTERED_KEY,
    classify_slack_sender,
    find_aurora_user_in_org,
    get_session_from_thread,
    get_workspace_member,
    org_allows_unregistered_slack,
)
from routes.user_preferences import ORG_SCOPED_PREFERENCE_KEYS
from utils.auth.connector_access import (
    Access,
    Grant,
    access_for,
    connector_access_cache_token,
    pop_connector_access,
    push_connector_access,
)

WORKSPACE = "uid-owner"
ADMIN = "uid-admin"


@pytest.fixture(autouse=True)
def _clear_member_cache():
    # The cache is process-wide, so one test's member must not answer another's.
    slack_events_helpers._member_cache.clear()
    yield
    slack_events_helpers._member_cache.clear()


def test_preference_key_is_stored_for_the_org():
    assert SLACK_ALLOW_UNREGISTERED_KEY in ORG_SCOPED_PREFERENCE_KEYS


def test_email_match_runs_as_that_account_even_when_guests_are_off():
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=ADMIN,
        installer_user_id=WORKSPACE,
        is_full_member=True,
        workspace_user_id=WORKSPACE,
        allow_unregistered=False,
    )
    assert (user_id, as_viewer, refusal) == (ADMIN, False, None)


def test_installer_is_used_when_the_profile_email_does_not_match():
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=None,
        installer_user_id=WORKSPACE,
        is_full_member=True,
        workspace_user_id=WORKSPACE,
        allow_unregistered=False,
    )
    assert (user_id, as_viewer, refusal) == (WORKSPACE, False, None)


@pytest.mark.parametrize("allow_unregistered", [True, False])
def test_installer_who_is_no_longer_a_full_member_is_refused(allow_unregistered):
    """Made a guest or removed from the workspace: connecting Slack once is not a way in for good."""
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=None,
        installer_user_id=WORKSPACE,
        is_full_member=False,
        workspace_user_id=WORKSPACE,
        allow_unregistered=allow_unregistered,
    )
    assert (user_id, as_viewer) == (None, False)
    assert refusal == slack_events_helpers._NOT_A_MEMBER


def test_unregistered_member_is_refused_when_the_org_disallows_it():
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=None,
        installer_user_id=None,
        is_full_member=True,
        workspace_user_id=WORKSPACE,
        allow_unregistered=False,
    )
    assert user_id is None
    assert as_viewer is False
    assert "without an account" in refusal


def test_unregistered_member_runs_as_a_general_viewer_when_allowed():
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=None,
        installer_user_id=None,
        is_full_member=True,
        workspace_user_id=WORKSPACE,
        allow_unregistered=True,
    )
    assert (user_id, as_viewer, refusal) == (WORKSPACE, True, None)


def test_guest_or_external_slack_user_is_refused():
    user_id, as_viewer, refusal = classify_slack_sender(
        matched_user_id=None,
        installer_user_id=None,
        is_full_member=False,
        workspace_user_id=WORKSPACE,
        allow_unregistered=True,
    )
    assert user_id is None
    assert "members of this Slack workspace" in refusal
    assert as_viewer is False


class _Slack:
    def __init__(self, user):
        self.user = user

    def _make_request(self, method, path, params):
        assert path == "users.info"
        return {"ok": True, "user": self.user}


def test_full_member_includes_the_profile_email():
    member = get_workspace_member(
        _Slack({"team_id": "T1", "profile": {"display_name": "Ada", "email": "ada@example.com"}}),
        "U1",
        "T1",
    )
    assert member == {"display_name": "Ada", "email": "ada@example.com"}


def test_workspace_member_is_served_from_cache():
    calls = {"n": 0}

    class _Counting(_Slack):
        def _make_request(self, method, path, params):
            calls["n"] += 1
            return super()._make_request(method, path, params)

    client = _Counting({"team_id": "T1", "profile": {"display_name": "Ada", "email": "ada@example.com"}})
    assert get_workspace_member(client, "U1", "T1")["email"] == "ada@example.com"
    assert get_workspace_member(client, "U1", "T1")["email"] == "ada@example.com"
    assert calls["n"] == 1


def test_users_info_failure_is_not_cached():
    calls = {"n": 0}

    class _Flaky:
        def _make_request(self, method, path, params):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("blip")
            return {"ok": True, "user": {"team_id": "T1", "profile": {"display_name": "Ada", "email": "ada@example.com"}}}

    assert get_workspace_member(_Flaky(), "U9", "T1") is None
    assert get_workspace_member(_Flaky(), "U9", "T1")["email"] == "ada@example.com"
    assert calls["n"] == 2


def test_member_cache_drops_entries_past_512(monkeypatch):
    monkeypatch.setattr(slack_events_helpers.time, "monotonic", lambda: 1000.0)
    for i in range(512):
        slack_events_helpers._member_cache[("T", f"U{i}")] = (1000.0, None)
    member = get_workspace_member(
        _Slack({"team_id": "T-new", "profile": {"display_name": "Ada", "email": "ada@example.com"}}),
        "U-new",
        "T-new",
    )
    assert member["email"] == "ada@example.com"
    assert list(slack_events_helpers._member_cache) == [("T-new", "U-new")]


def test_slack_guest_is_not_a_workspace_member():
    member = get_workspace_member(
        _Slack({"team_id": "T1", "is_restricted": True, "profile": {"email": "ada@example.com"}}),
        "U2",
        "T1",
    )
    assert member is None


def test_missing_guest_preference_allows_them(monkeypatch):
    monkeypatch.setattr(
        "utils.auth.stateless_auth.get_org_preference",
        lambda org_id, key, default=None, strict=False: default,
    )
    assert org_allows_unregistered_slack("org-1") is True


def test_guest_preference_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(
        "utils.auth.stateless_auth.get_org_preference",
        lambda org_id, key, default=None, strict=False: False,
    )
    assert org_allows_unregistered_slack("org-1") is False


def test_guest_preference_read_error_denies(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("utils.auth.stateless_auth.get_org_preference", boom)
    assert org_allows_unregistered_slack("org-1") is False


def test_no_org_does_not_allow_guests():
    assert org_allows_unregistered_slack("") is False


def test_pinned_access_is_a_general_viewer_and_does_not_leak():
    viewer = Access([Grant("cloudflare", "", "", "admin")], ["viewer"])
    token = push_connector_access(viewer)
    try:
        access = access_for("uid-owner")
        assert access.may_use("cloudflare") is False
        assert access.may_use("datadog") is True
        assert access.checked_as() == "general viewer"
        assert connector_access_cache_token() == viewer.revision()
    finally:
        pop_connector_access(token)
    assert connector_access_cache_token() == ""


class _Cursor:
    def __init__(self, rows=None, error=None):
        self.rows = list(rows or [])
        self.error = error
        self.params = []
        self.one = list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, _sql, params=None):
        if self.error:
            raise self.error
        self.params.append(params)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.one.pop(0) if self.one else None


class _Conn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self._cursor


class _Pool:
    def __init__(self, cursor):
        self._cursor = cursor

    def get_admin_connection(self):
        return _Conn(self._cursor)


def _set(monkeypatch, name, value):
    # Patch the module the function was defined on. sys.modules can point at a stub.
    monkeypatch.setitem(find_aurora_user_in_org.__globals__, name, value)


def _patch_pool(monkeypatch, cursor):
    _set(monkeypatch, "db_pool", _Pool(cursor))


def test_exact_email_match_wins(monkeypatch):
    _patch_pool(monkeypatch, _Cursor([("uid-exact", "Ada@example.com")]))
    assert find_aurora_user_in_org("Ada@example.com", "org-1") == "uid-exact"


def test_one_case_insensitive_email_matches(monkeypatch):
    _patch_pool(monkeypatch, _Cursor([("uid-fold", "ada@example.com")]))
    assert find_aurora_user_in_org("Ada@example.com", "org-1") == "uid-fold"


def test_two_case_variants_without_an_exact_match_are_ambiguous(monkeypatch):
    _patch_pool(monkeypatch, _Cursor([
        ("uid-a", "ada@example.com"),
        ("uid-b", "ADA@example.com"),
    ]))
    assert find_aurora_user_in_org("Ada@example.com", "org-1") is None


def test_missing_email_matches_nobody(monkeypatch):
    _patch_pool(monkeypatch, _Cursor([]))
    assert find_aurora_user_in_org("ada@example.com", "org-1") is None


def test_email_lookup_error_matches_nobody(monkeypatch):
    _patch_pool(monkeypatch, _Cursor(error=RuntimeError("db down")))
    assert find_aurora_user_in_org("ada@example.com", "org-1") is None


def test_guest_does_not_resume_the_owner_rca_session(monkeypatch):
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: ("inc-1", "sess-rca"))
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: False)
    _patch_pool(monkeypatch, _Cursor())
    assert get_session_from_thread("uid", "C1", "1.2", access_as="general_viewer") == (None, None)
    assert get_session_from_thread("uid", "C1", "1.2") == ("sess-rca", "inc-1")


# --- an incident's own Slack channel: what is asked there is a follow-up on the incident ---

class _Channel:
    """Slack's word on whether the channel is private."""

    def __init__(self, info):
        self.info = info

    def get_channel_info(self, channel):
        return self.info


_PUBLIC = _Channel({"is_private": False})


def _incident_of(monkeypatch, *rows, thread_ts=None, channel="C0INCIDENT", client=_PUBLIC, may_write=True):
    """rows: (id, RCA session, owner, found by its notification, the thread is under its RCA)."""
    get_incident_by_slack_message = find_aurora_user_in_org.__globals__["get_incident_by_slack_message"]
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: "org-1")
    monkeypatch.setattr("utils.auth.enforcer.enforce_with_reload",
                        lambda user, org, resource, action: may_write and (resource, action) == ("incidents", "write"))
    cursor = _Cursor(list(rows))
    _patch_pool(monkeypatch, cursor)
    found = get_incident_by_slack_message("uid", thread_ts, channel, client)
    return found, cursor


@pytest.mark.parametrize("row,expected", [
    pytest.param([("inc-1", "sess-rca", "uid", False, False)], ("inc-1", "sess-rca"), id="owner-carries-on-the-rca"),
    pytest.param([("inc-1", "sess-rca", "someone-else", False, False)], ("inc-1", None),
                 id="colleague-asks-beside-it"),
    pytest.param([("inc-1", None, "uid", False, False)], ("inc-1", None), id="no-rca-session"),
    pytest.param([], (None, None), id="no-incident-with-a-finished-report-there"),
    # Several incidents with a finished report share the channel.
    pytest.param([("inc-1", "sess-1", "uid", False, True), ("inc-2", "sess-2", "uid", False, False)],
                 ("inc-1", "sess-1"), id="the-thread-is-under-one-incidents-rca"),
    pytest.param([("inc-2", "sess-2", "uid", False, False), ("inc-1", "sess-1", "uid", False, False)],
                 (None, None), id="nothing-says-which-of-several-incidents"),
])
def test_incident_of_its_own_channel(monkeypatch, row, expected):
    found, cursor = _incident_of(monkeypatch, *row)
    assert found == expected
    # One org's incidents only, and the thread asked in decides between several.
    assert cursor.params[0] == {"ts": None, "channel": "C0INCIDENT", "org": "org-1"}


@pytest.mark.parametrize("client", [
    pytest.param(_Channel({"is_private": True}), id="private"),
    pytest.param(_Channel({}), id="slack-does-not-say"),
    pytest.param(_Channel(None), id="slack-could-not-be-asked"),
    pytest.param(None, id="no-client"),
])
def test_question_in_a_private_incident_channel_is_not_tied_to_the_incident(monkeypatch, client):
    # The chat would hold the channel's messages where the whole org can read them.
    found, _ = _incident_of(monkeypatch, ("inc-1", "sess-rca", "uid", False, False), client=client)
    assert found == (None, None)


def test_a_notification_thread_names_its_incident_whatever_the_channel(monkeypatch):
    found, _ = _incident_of(monkeypatch, ("inc-card", "sess-card", "uid", True, False),
                            ("inc-2", "sess-2", "uid", False, False), thread_ts="1.2",
                            client=_Channel({"is_private": True}))
    assert found == ("inc-card", "sess-card")


@pytest.mark.parametrize("by_notification", [True, False])
def test_owner_who_may_not_change_incidents_does_not_carry_on_the_rca(monkeypatch, by_notification):
    # Carrying on the RCA session has the report written again.
    found, _ = _incident_of(monkeypatch, ("inc-1", "sess-rca", "uid", by_notification, False), may_write=False)
    assert found == ("inc-1", None)


def test_thread_in_an_incidents_own_channel_is_a_follow_up_on_it(monkeypatch):
    asked = []
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: asked.append(args) or ("inc-1", "sess-rca"))
    assert get_session_from_thread("uid", "C0INCIDENT", "1.2", client=_PUBLIC) == ("sess-rca", "inc-1")
    assert asked == [("uid", "1.2", "C0INCIDENT", _PUBLIC)]


@pytest.mark.parametrize("tied, carries_on_any_chat", [(("inc-1", None), True), ((None, None), False)])
def test_thread_not_tied_to_an_incident_carries_on_no_chat_that_is(monkeypatch, tied, carries_on_any_chat):
    # The incident's channel was made private, its investigation runs again, or several
    # incidents share the thread: the chat of that thread may be one the org can read.
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: tied)
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: True)
    cursor = _Cursor([None])
    sql = []
    execute = cursor.execute
    cursor.execute = lambda statement, params=None: (sql.append(statement), execute(statement, params))
    _patch_pool(monkeypatch, cursor)
    assert get_session_from_thread("uid", "C0INCIDENT", "1.2", client=_PUBLIC) == (None, tied[0])
    assert cursor.params[0][-2:] == (carries_on_any_chat, "C0INCIDENT")
    assert "own.slack_incident_channel = %s" in sql[0]
    assert "chat_sessions.incident_id IS NULL" in sql[0]
    assert "rca.aurora_chat_session_id::text = chat_sessions.id" in sql[0]


def test_guest_in_an_incidents_own_channel_never_resumes_its_rca(monkeypatch):
    asked = []
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: asked.append(args) or (None, None))
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: False)
    _patch_pool(monkeypatch, _Cursor())
    assert get_session_from_thread("uid", "C0INCIDENT", "1.2", access_as="general_viewer") == (None, None)
    assert asked == [("uid", "1.2", None, None)]  # the channel is not looked up for a guest


def test_thread_lookup_keeps_guest_and_owner_sessions_apart(monkeypatch):
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (None, None))
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: True)
    cursor = _Cursor([("sess-guest", {}), None])
    _patch_pool(monkeypatch, cursor)
    assert get_session_from_thread("uid", "C1", "1.2", access_as="general_viewer") == ("sess-guest", None)
    assert cursor.params[0][4] == "general_viewer"

    owner = _Cursor([("sess-owner", {}), None])
    _patch_pool(monkeypatch, owner)
    assert get_session_from_thread("uid", "C1", "1.2") == ("sess-owner", None)
    assert owner.params[0][4] == ""


@pytest.mark.parametrize("sender, account", [
    ({"matched_user_id": "uid-match", "installer_user_id": None, "member": {"email": "a@x.io"}}, "uid-match"),
    ({"matched_user_id": None, "installer_user_id": "uid-inst", "member": {"email": "a@x.io"}}, "uid-inst"),
    # Made a guest, removed, or Slack's lookup failed: a message is refused, so a button is too.
    ({"matched_user_id": None, "installer_user_id": "uid-inst", "member": None}, None),
    # No account: buttons act on the org's data, which the general viewer may not.
    ({"matched_user_id": None, "installer_user_id": None, "member": {"email": "a@x.io"}}, None),
    ({"matched_user_id": None, "installer_user_id": None, "member": None}, None),
])
def test_a_button_click_runs_as_the_account_a_message_would(monkeypatch, sender, account):
    described = {"workspace_user_id": WORKSPACE, "org_id": "org-1", **sender}
    monkeypatch.setattr(slack_events_helpers, "describe_slack_sender", lambda slack_user, team: described)

    def never(org_id):
        raise AssertionError("a button never reads the unregistered-users setting")

    monkeypatch.setattr(slack_events_helpers, "org_allows_unregistered_slack", never)

    assert slack_events_helpers.aurora_user_for_slack_sender("U1", "T1") == account


@pytest.fixture
def threads(db_session, monkeypatch):
    """The two tables the thread lookup reads, through the test's connection."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    with db_session.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE chat_sessions (id varchar(50), user_id text, org_id text, "
                       "incident_id uuid, ui_state jsonb, created_at timestamp DEFAULT now())")
        cursor.execute("CREATE TEMP TABLE incidents (id uuid, org_id text, user_id text, "
                       "aurora_chat_session_id uuid, slack_incident_channel text)")
        meta = '{"triggerMetadata": {"source": "slack", "channel": "C1", "thread_ts": "1.2"}}'
        cursor.execute("INSERT INTO chat_sessions (id, user_id, org_id, ui_state) VALUES (%s, 'uid', 'org-1', %s)",
                       (_RCA_CHAT, meta))
        cursor.execute("INSERT INTO incidents VALUES (%s, 'org-1', 'uid', %s, NULL)", (_INCIDENT, _RCA_CHAT))

    @contextmanager
    def connection():
        yield db_session

    pool = MagicMock()
    pool.get_admin_connection = connection
    _set(monkeypatch, "db_pool", pool)
    _set(monkeypatch, "set_rls_context", lambda *args, **kwargs: "org-1")
    monkeypatch.setattr("utils.auth.enforcer.enforce_with_reload", lambda user, org, resource, action: (
        (user, org, resource, action) == ("uid", "org-1", "incidents", "write") and _may_change_incidents()))
    return db_session


def _may_change_incidents():
    return True


_RCA_CHAT = "22222222-2222-2222-2222-222222222222"
_INCIDENT = "33333333-3333-3333-3333-333333333333"


def test_an_owner_who_may_no_longer_change_incidents_does_not_carry_on_the_investigation(threads, monkeypatch):
    # A follow-up left this thread on the investigation's chat. Its owner is a viewer now.
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (_INCIDENT, None))

    assert get_session_from_thread("uid", "C1", "1.2", client=_PUBLIC) == (None, _INCIDENT)


def test_a_question_beside_an_incident_carries_on_its_own_chat(threads, monkeypatch):
    with threads.cursor() as cursor:
        cursor.execute("INSERT INTO chat_sessions (id, user_id, org_id, ui_state, created_at) "
                       "SELECT 'sess-qa', user_id, org_id, ui_state, now() - interval '1 hour' FROM chat_sessions")
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (_INCIDENT, None))

    assert get_session_from_thread("uid", "C1", "1.2", client=_PUBLIC) == ("sess-qa", None)


def test_a_thread_no_lookup_ties_to_an_incident_still_finds_the_investigation_it_started(threads, monkeypatch):
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (None, None))

    assert get_session_from_thread("uid", "C1", "1.2", client=_PUBLIC) == (_RCA_CHAT, _INCIDENT)


def _cannot_be_read():
    raise RuntimeError("policy store down")


@pytest.mark.parametrize("right", [lambda: False, _cannot_be_read])
def test_an_investigation_found_by_its_thread_alone_still_asks_for_the_right_to_change_incidents(
        threads, monkeypatch, right):
    """The incident lookup found nothing or failed, so the right it asks for was never asked."""
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (None, None))
    monkeypatch.setattr(sys.modules[__name__], "_may_change_incidents", right)

    assert get_session_from_thread("uid", "C1", "1.2", client=_PUBLIC) == (None, None)


def test_a_guest_is_never_handed_an_investigation_by_its_thread(threads, monkeypatch):
    """An investigation started from a guest's question keeps the guest's pin on its chat.
    The guest shares a user id with the workspace's owner, whose right would be read."""
    with threads.cursor() as cursor:
        cursor.execute("UPDATE chat_sessions SET ui_state = jsonb_set(ui_state, '{triggerMetadata,access_as}', "
                       "'\"general_viewer\"')")
    _set(monkeypatch, "get_incident_by_slack_message", lambda *args: (None, None))

    assert get_session_from_thread("uid", "C1", "1.2", access_as="general_viewer") == (None, None)
