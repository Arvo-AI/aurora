"""A person's DM to Aurora is answered like an @mention; nothing else in a DM starts a chat."""

import pytest

from routes.slack import slack_events, slack_events_helpers
from routes.slack.slack_events import is_direct_message_to_aurora

TEAM = "T012TEAM01"
ASKER = "U012ASKER1"
DM = "D012DIRECT"
OWNER = "uid-owner"
ADA = "uid-ada"


def _dm(**overrides):
    event = {
        "type": "message",
        "channel_type": "im",
        "channel": DM,
        "user": ASKER,
        "text": "why is checkout slow?",
        "ts": "1700000000.000100",
    }
    event.update(overrides)
    return event


def test_a_person_writing_to_aurora_is_a_direct_message():
    assert is_direct_message_to_aurora(_dm()) is True


@pytest.mark.parametrize("subtype", ["message_changed", "message_deleted", "bot_message", "channel_join"])
def test_edits_deletions_and_bot_messages_are_not(subtype):
    assert is_direct_message_to_aurora(_dm(subtype=subtype)) is False


def test_aurora_own_reply_is_not():
    assert is_direct_message_to_aurora(_dm(bot_id="B012AURORA")) is False


def test_a_message_without_a_sender_is_not():
    assert is_direct_message_to_aurora(_dm(user=None)) is False


def test_an_empty_message_is_not():
    assert is_direct_message_to_aurora(_dm(text="   ")) is False


@pytest.mark.parametrize("channel_type", ["channel", "group", "mpim"])
def test_channel_and_group_messages_are_not(channel_type):
    assert is_direct_message_to_aurora(_dm(channel_type=channel_type)) is False


def test_app_mention_is_not_a_direct_message():
    assert is_direct_message_to_aurora(_dm(type="app_mention")) is False


@pytest.mark.parametrize("subtype", ["file_share", "thread_broadcast"])
def test_a_file_or_a_broadcast_thread_reply_is_still_a_direct_message(subtype):
    assert is_direct_message_to_aurora(_dm(subtype=subtype)) is True


class _FakeClient:
    def __init__(self):
        self.sent = []

    def send_message(self, channel, text, thread_ts=None):
        self.sent.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ts": "1700000000.000200"}


@pytest.fixture
def wired(monkeypatch):
    """Every outside call of the @mention path replaced; records what reached Aurora."""
    client = _FakeClient()
    calls = {"aurora": [], "noted": [], "client": client, "last_dm_session": None, "linked": []}

    monkeypatch.setattr(slack_events, "describe_slack_sender", lambda slack_user, team: {
        "workspace_user_id": OWNER,
        "installer_user_id": None,
        "matched_user_id": ADA,
        "member": {"display_name": "Ada"},
        "org_id": "org-1",
    })
    monkeypatch.setattr(slack_events, "get_slack_client_for_user", lambda user_id: client)
    monkeypatch.setattr(slack_events, "get_user_token_data", lambda user_id, provider: {"bot_user_id": "U012BOT000"})
    monkeypatch.setattr(slack_events, "get_channel_context_with_threads", lambda *a, **k: "context")
    monkeypatch.setattr(slack_events, "send_message_to_aurora", lambda **kw: calls["aurora"].append(kw))
    monkeypatch.setattr(slack_events, "_note_channel_message", lambda event, team: calls["noted"].append(event))
    monkeypatch.setattr(slack_events, "get_latest_dm_session", lambda *a: calls["last_dm_session"])
    monkeypatch.setattr(slack_events, "link_dm_thread", lambda *a: calls["linked"].append(a))
    monkeypatch.setattr(slack_events, "get_session_from_thread", lambda *a, **k: (None, None))
    monkeypatch.setattr(slack_events, "get_incident_by_slack_message",
                        lambda *a: calls.get("own_channel", (None, None)))
    monkeypatch.setattr(slack_events, "get_thread_messages", lambda *a, **k: [])
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr("utils.auth.viewer_run.viewer_may_run", lambda user_id, org_id: True)
    return calls


def _deliver(event):
    slack_events.process_event_callback({"type": "event_callback", "team_id": TEAM, "event": event})


def test_dm_starts_a_chat_as_the_sender(wired):
    _deliver(_dm())
    assert len(wired["aurora"]) == 1
    assert wired["aurora"][0]["user_id"] == ADA


def test_dm_chat_keeps_the_dm_channel(wired):
    _deliver(_dm())
    assert wired["aurora"][0]["channel"] == DM


def test_dm_reply_is_threaded_under_the_question(wired):
    _deliver(_dm())
    assert wired["client"].sent[0]["thread_ts"] == "1700000000.000100"


def test_dm_is_not_handed_to_the_channel_reader(wired):
    _deliver(_dm())
    assert wired["noted"] == []


def test_aurora_own_dm_reply_starts_nothing(wired):
    _deliver(_dm(bot_id="B012AURORA", subtype="bot_message"))
    assert wired["aurora"] == []


def test_an_edited_dm_starts_nothing(wired):
    _deliver(_dm(subtype="message_changed"))
    assert wired["aurora"] == []


def test_channel_message_still_goes_to_the_channel_reader(wired):
    _deliver(_dm(channel_type="channel", channel="C012PUBLIC"))
    assert len(wired["noted"]) == 1


def test_channel_message_does_not_start_a_chat(wired):
    _deliver(_dm(channel_type="channel", channel="C012PUBLIC"))
    assert wired["aurora"] == []


def test_a_dm_with_a_screenshot_starts_a_chat(wired):
    _deliver(_dm(subtype="file_share"))
    assert len(wired["aurora"]) == 1


def test_a_top_level_follow_up_continues_the_last_dm_chat(wired):
    wired["last_dm_session"] = "session-earlier"
    _deliver(_dm(text="and staging?"))
    assert wired["aurora"][0]["session_id"] == "session-earlier"


def test_a_continued_dm_chat_does_not_reread_the_conversation(wired):
    wired["last_dm_session"] = "session-earlier"
    _deliver(_dm(text="and staging?"))
    assert wired["aurora"][0]["channel_context"] is None


def test_a_dm_with_no_recent_chat_starts_a_new_one(wired):
    _deliver(_dm())
    assert wired["aurora"][0]["session_id"] is None


def test_a_thread_reply_with_no_chat_of_its_own_starts_a_new_one(wired):
    wired["last_dm_session"] = "session-earlier"
    _deliver(_dm(thread_ts="1700000000.000050"))
    assert wired["aurora"][0]["session_id"] is None


def test_a_continued_dm_chat_links_the_new_thread(wired):
    wired["last_dm_session"] = "session-earlier"
    _deliver(_dm(text="and staging?"))
    assert wired["linked"] == [(ADA, "session-earlier", "1700000000.000100")]


def test_a_new_dm_chat_records_its_first_thread(wired):
    _deliver(_dm())
    assert wired["aurora"][0]["dm_threads"] == ["1700000000.000100"]


def test_a_new_dm_chat_links_nothing_yet(wired):
    _deliver(_dm())
    assert wired["linked"] == []


def test_a_top_level_mention_in_an_incidents_own_channel_is_a_follow_up_on_it(wired):
    wired["own_channel"] = ("inc-1", "sess-rca")
    _deliver(_dm(type="app_mention", channel_type="channel", channel="C0INCIDENT"))
    [run] = wired["aurora"]
    assert (run["incident_id"], run["session_id"]) == ("inc-1", "sess-rca")
    # The RCA session does not hold what people said in the channel: it is still read.
    assert run["channel_context"] == "context"


def test_a_dm_is_never_looked_up_as_an_incident_channel(wired):
    wired["own_channel"] = ("inc-1", "sess-rca")
    _deliver(_dm())
    [run] = wired["aurora"]
    assert (run["incident_id"], run["session_id"]) == (None, None)


def test_a_channel_mention_records_no_dm_threads(wired):
    _deliver(_dm(type="app_mention", channel_type="channel", channel="C012PUBLIC"))
    assert wired["aurora"][0]["dm_threads"] is None


def test_run_metadata_carries_the_dm_threads():
    from routes.slack.slack_events_helpers import _slack_run_metadata
    assert _slack_run_metadata("D1", "2", dm_threads=["1", "2"])["dm_threads"] == ["1", "2"]


@pytest.fixture
def guest(wired, monkeypatch):
    """The sender has no Aurora account and the org lets such people ask."""
    monkeypatch.setattr(slack_events, "describe_slack_sender", lambda slack_user, team: {
        "workspace_user_id": OWNER,
        "installer_user_id": None,
        "matched_user_id": None,
        "member": {"display_name": "Guest"},
        "org_id": "org-1",
    })
    monkeypatch.setattr(slack_events_helpers, "org_allows_unregistered_slack", lambda org_id: True)
    return wired


def test_a_dm_from_someone_without_an_account_is_answered_as_a_general_viewer(guest):
    _deliver(_dm())
    assert guest["aurora"][0]["access_as"] == "general_viewer"


def test_an_at_mention_from_someone_without_an_account_is_still_answered(guest):
    _deliver(_dm(type="app_mention", channel_type="channel", channel="C012PUBLIC"))
    assert guest["aurora"][0]["access_as"] == "general_viewer"
