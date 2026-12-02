"""Aurora's answer to a question that came by text: it goes to the member who
asked, on a number that is still theirs and still on, and a text never files
anything in Jira."""

from unittest.mock import MagicMock

import pytest

import utils.cache.redis_client as redis_client

# task.py refuses to import without Redis. Leave a live client alone.
if redis_client.get_redis_client() is None:
    redis_client.get_redis_client = lambda: MagicMock(name="redis")

import chat.background.task as task
from utils.notifications import text_recipients, text_service

PHONE = "+14155550123"
META = {"source": "text", "phone": PHONE, "chat_id": "chat-1"}


@pytest.fixture
def texting(monkeypatch):
    state = {"owner": {"id": 7, "org_id": "org-1", "user_id": "asker", "is_enabled": True}, "sent": [], "saved": "The node pool ran out of memory."}
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone: state["owner"])
    monkeypatch.setattr(text_service, "send_text", lambda phone, body: state["sent"].append((phone, body)) or True)
    monkeypatch.setattr(task, "_last_saved_assistant_text", lambda user_id, session_id, prefix: state["saved"])
    return state


def test_the_answer_is_texted_to_the_member_who_asked(texting):
    assert task._send_response_to_text("asker", "s1", META) is True
    assert texting["sent"] == [(PHONE, "The node pool ran out of memory.")]


def test_a_number_that_moved_to_someone_else_does_not_get_the_askers_answer(texting):
    """While Aurora was working the phone texted another account's code. The
    answer was written for the member who asked, with their access: it is not
    sent to whoever the number belongs to now."""
    texting["owner"] = {"id": 8, "org_id": "org-2", "user_id": "someone-else", "is_enabled": True}
    assert task._send_response_to_text("asker", "s1", META) is False
    assert texting["sent"] == []


@pytest.mark.parametrize("owner", [None, {"id": 7, "org_id": "org-1", "user_id": "asker", "is_enabled": False}])
def test_no_answer_after_stop_or_after_the_number_is_gone(texting, owner):
    texting["owner"] = owner
    assert task._send_response_to_text("asker", "s1", META) is False
    assert texting["sent"] == []


def test_a_forced_message_replaces_whatever_was_saved(texting):
    """A run that was blocked or did not finish must not send the answer to the
    previous question, which is what the reused conversation last saved."""
    assert task._send_response_to_text("asker", "s1", META, force_text=task._CHAT_ERROR_FALLBACK) is True
    assert texting["sent"] == [(PHONE, text_service.reply_text(task._CHAT_ERROR_FALLBACK))]


def test_nothing_saved_and_nothing_forced_sends_nothing(texting):
    texting["saved"] = None
    assert task._send_response_to_text("asker", "s1", META) is False
    assert task._send_response_to_text("asker", "s1", META, fallback_text="Sorry, something went wrong.") is True
    assert texting["sent"] == [(PHONE, "Sorry, something went wrong.")]


def test_a_killed_workers_text_question_is_answered_with_the_interrupted_notice(texting):
    task._notify_orphaned_chat_reply("asker", "s1", {"triggerMetadata": META})
    assert texting["sent"] == [(PHONE, text_service.reply_text(task._WORKER_LOST_REPLY))]


def test_a_question_by_text_files_nothing_in_jira(monkeypatch):
    """Text is read-only. The Jira step that follows an investigation must not
    run for it, whatever the organization's comment-back setting."""
    import sys
    import types

    jira_routes = types.ModuleType("routes.jira.jira_routes")
    jira_routes.jira_comment_back_enabled = lambda user_id: True
    monkeypatch.setitem(sys.modules, "routes.jira.jira_routes", jira_routes)
    monkeypatch.setattr(task, "_session_has_successful_jira_action", lambda session_id, user_id: False)
    context = {"integrations": {"jira": True}}
    assert task._should_file_in_jira({**context, "source": "pagerduty"}, "s1", "u1") is True
    assert task._should_file_in_jira({**context, "source": "text"}, "s1", "u1") is False
