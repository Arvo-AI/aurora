"""Every question Slack hands to Aurora goes through the chat's queue: two asked
quickly about one investigation share its chat, and run one after the other."""

import importlib

import pytest

from routes.slack import slack_events_helpers as helpers
from utils.notifications import text_turns


def _ask(text, **where):
    return helpers.send_message_to_aurora(
        "u1", text, "C0INCIDENT", thread_ts="1.1", thinking_message_ts="9.9", **where)


def test_a_follow_up_on_an_investigation_is_queued_in_its_chat(monkeypatch):
    queued = []
    monkeypatch.setattr(text_turns, "ask_run", lambda session_id, run: queued.append((session_id, run)))
    monkeypatch.setattr(helpers, "_resolve_channel_label", lambda user_id, channel: "#inc-1")
    task = importlib.import_module("chat.background.task")  # the copy the helper imports from
    started = []
    monkeypatch.setattr(task.run_background_chat, "delay", lambda **kwargs: started.append(kwargs))

    assert _ask("why did it fail?", incident_id="inc-1", session_id="rca-session") is True

    [(session_id, run)] = queued
    assert session_id == run["session_id"] == "rca-session"
    assert run["user_id"] == "u1"
    assert run["incident_id"] == "inc-1"
    assert run["send_notifications"] is False
    assert run["initial_message"].startswith("[Slack message from channel #inc-1]\n\nwhy did it fail?")
    # follows_rca: the agent is told the report is rewritten and posted after its answer.
    assert run["trigger_metadata"] == {
        "source": "slack", "channel": "C0INCIDENT", "thread_ts": "1.1", "thinking_message_ts": "9.9",
        "follows_rca": True}
    assert started == []  # nothing starts beside the queue


def test_a_question_in_a_new_chat_is_queued_under_that_chat(monkeypatch):
    queued = []
    monkeypatch.setattr(text_turns, "ask_run", lambda session_id, run: queued.append((session_id, run)))
    monkeypatch.setattr(helpers, "_resolve_channel_label", lambda user_id, channel: "#general")
    task = importlib.import_module("chat.background.task")
    monkeypatch.setattr(task, "create_background_chat_session", lambda **kwargs: "new-session")

    assert _ask("is prod healthy?", incident_id="inc-1") is True

    [(session_id, run)] = queued
    assert session_id == run["session_id"] == "new-session"
    assert run["incident_id"] is None  # a question about the incident, not its investigation
    assert "follows_rca" not in run["trigger_metadata"]


def _queued(access_as=None, **meta):
    meta = {"source": "slack", "channel": "C1", "thread_ts": "1.1", "thinking_message_ts": "9.9",
            "slack_user_id": "U1", "slack_team_id": "T1", **meta}
    if access_as:
        meta["access_as"] = access_as
    return {"user_id": "u1", "session_id": "s1", "initial_message": "q", "trigger_metadata": meta}


MEMBER = {"display_name": "Sam", "email": "sam@example.com"}


@pytest.fixture
def at_its_turn(monkeypatch):
    """What is read when a queued question's turn comes; each part can be changed.

    By default the sender is a full member with the account the question runs as,
    in an org that lets viewers chat and with the right to change incidents.
    """
    import utils.auth.enforcer as enforcer
    import utils.auth.stateless_auth as auth
    import utils.auth.viewer_run as viewer_run

    task = importlib.import_module("chat.background.task")
    now = {
        "sender": {"workspace_user_id": "owner", "installer_user_id": None, "matched_user_id": "u1",
                   "member": dict(MEMBER), "org_id": "org-1"},
        "org": "org-1", "guests_on": True, "viewers_on": True, "may_change_incidents": True,
        "said": [], "asked": [], "looked_up": [],
    }

    def read(name):
        def _read(*args):
            value = now[name]
            if isinstance(value, Exception):
                raise value
            return value
        return _read

    def describe(slack_user_id, team_id):
        now["looked_up"].append((slack_user_id, team_id))
        return read("sender")()

    def enforce(*args):
        now["asked"].append(args)
        return read("may_change_incidents")()

    monkeypatch.setattr(helpers, "describe_slack_sender", describe)
    monkeypatch.setattr(helpers, "org_allows_unregistered_slack", read("guests_on"))
    monkeypatch.setattr(auth, "get_org_id_for_user", read("org"))
    monkeypatch.setattr(viewer_run, "viewer_may_run", read("viewers_on"))
    monkeypatch.setattr(enforcer, "enforce_with_reload", enforce)
    monkeypatch.setattr(task, "_send_response_to_slack",
                        lambda user_id, session_id, meta, force_text=None: now["said"].append((session_id, force_text)))
    return now


def _as_guest(now):
    """The sender has no Aurora account: the question runs as the workspace's owner, as a general viewer."""
    now["sender"].update(matched_user_id=None, workspace_user_id="u1")


def _refused(now, run):
    refused = helpers.refuse_if_no_longer_allowed(run)
    # Its "Thinking..." is not left standing.
    assert now["said"] == ([("s1", helpers._NO_LONGER_ALLOWED)] if refused else [])
    return refused


@pytest.mark.parametrize("access_as, org, guests_on, viewers_on, refused", [
    ("general_viewer", "org-1", True, False, False),   # no account: the org's setting for them decides
    ("general_viewer", "org-1", False, True, True),
    (None, "org-1", False, True, False),               # an account: the Access tab's switch decides
    (None, "org-1", True, False, True),
    ("general_viewer", None, True, True, True),        # the org could not be read: nobody is let in
    (None, None, True, True, True),
])
def test_a_queued_question_is_checked_again_when_its_turn_comes(at_its_turn, access_as, org, guests_on,
                                                                viewers_on, refused):
    if access_as:
        _as_guest(at_its_turn)
    at_its_turn.update(org=org, guests_on=guests_on, viewers_on=viewers_on)

    assert _refused(at_its_turn, _queued(access_as)) is refused
    assert at_its_turn["looked_up"] == [("U1", "T1")]


@pytest.mark.parametrize("change, access_as", [
    ({"member": None, "matched_user_id": None}, None),               # made a guest of the workspace, or removed
    ({"member": None}, "general_viewer"),
    ({"matched_user_id": "someone-else"}, None),                     # the email now belongs to another account
    ({"matched_user_id": None, "workspace_user_id": "u1"}, None),    # the account is gone: no longer more than a guest
    ({"matched_user_id": "u1"}, "general_viewer"),                   # given an account since: not a guest's question
    ({"workspace_user_id": None, "matched_user_id": None}, "general_viewer"),   # Slack was disconnected
    # The person who connected Slack, running as that account without an email match, then removed.
    ({"member": None, "matched_user_id": None, "installer_user_id": "u1"}, None),
], ids=["left the workspace", "guest left", "other account", "account removed", "account added", "disconnected",
        "installer removed"])
def test_a_sender_who_is_no_longer_who_the_question_runs_as_is_refused(at_its_turn, change, access_as):
    if access_as:
        _as_guest(at_its_turn)
    assert helpers.refuse_if_no_longer_allowed(_queued(access_as)) is False
    at_its_turn["sender"].update(change)

    assert _refused(at_its_turn, _queued(access_as)) is True


def test_the_installer_still_runs_as_their_account_while_a_full_member(at_its_turn):
    """Their Slack email matches no account, so the account that connected Slack is who they run as."""
    at_its_turn["sender"].update(matched_user_id=None, installer_user_id="u1")

    assert _refused(at_its_turn, dict(_queued(), incident_id="inc-1")) is False


@pytest.mark.parametrize("missing", ["slack_user_id", "slack_team_id"])
def test_a_question_that_does_not_say_who_asked_is_refused(at_its_turn, missing):
    """Queued by a version that did not record it: nobody can be looked up."""
    run = _queued(**{missing: None})

    assert _refused(at_its_turn, run) is True
    assert at_its_turn["looked_up"] == []


@pytest.mark.parametrize("unreadable", ["sender", "guests_on", "org", "viewers_on", "may_change_incidents"])
def test_access_that_cannot_be_read_is_a_refusal_with_its_reason_said(at_its_turn, unreadable):
    """Left to raise, the question went back to the head of its chat's queue and
    everything behind it waited, with nobody told."""
    guest = unreadable == "guests_on"
    if guest:
        _as_guest(at_its_turn)
    run = dict(_queued("general_viewer" if guest else None), incident_id=None if guest else "inc-1")
    assert helpers.refuse_if_no_longer_allowed(run) is False
    at_its_turn[unreadable] = ConnectionError("database down")

    assert _refused(at_its_turn, run) is True


def test_a_refused_question_is_dropped_even_if_slack_cannot_be_told(at_its_turn, monkeypatch):
    task = importlib.import_module("chat.background.task")

    def _down(*a, **k):
        raise ConnectionError("slack down")

    at_its_turn["viewers_on"] = False
    monkeypatch.setattr(task, "_send_response_to_slack", _down)

    assert helpers.refuse_if_no_longer_allowed(_queued()) is True


@pytest.mark.parametrize("access_as, may_change_incidents, refused", [
    (None, True, False),
    (None, False, True),               # made a viewer while the question waited
    ("general_viewer", True, True),    # nobody without an account carries on an investigation
])
def test_a_queued_follow_up_on_an_incident_still_needs_the_right_to_change_it(at_its_turn, access_as,
                                                                              may_change_incidents, refused):
    if access_as:
        _as_guest(at_its_turn)
    at_its_turn["may_change_incidents"] = may_change_incidents

    assert helpers.refuse_if_no_longer_allowed(dict(_queued(access_as), incident_id="inc-1")) is refused
    assert at_its_turn["asked"] == ([] if access_as else [("u1", "org-1", "incidents", "write")])
    # A question that is not about an incident's investigation is not asked for it.
    assert helpers.refuse_if_no_longer_allowed(dict(_queued(access_as), incident_id=None)) is False
    assert len(at_its_turn["asked"]) == (0 if access_as else 1)


def test_the_question_records_who_asked_and_in_which_workspace(monkeypatch):
    queued = []
    monkeypatch.setattr(text_turns, "ask_run", lambda session_id, run: queued.append(run))
    monkeypatch.setattr(helpers, "_resolve_channel_label", lambda user_id, channel: "#general")

    assert _ask("is prod healthy?", session_id="s1", slack_sender=("U1", "T1")) is True

    meta = queued[0]["trigger_metadata"]
    assert (meta["slack_user_id"], meta["slack_team_id"]) == ("U1", "T1")
