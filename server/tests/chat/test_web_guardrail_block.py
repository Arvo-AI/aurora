"""A message the input check blocks gets a reply in the web chat, saved with
the chat, instead of a turn that ends with no answer. Background chats already
post and save their own reply, so they're left alone here."""

import asyncio
from types import SimpleNamespace

import pytest


@pytest.fixture
def chatbot(monkeypatch):
    import importlib
    from chat import guardrail_block

    # The module the helper will import from: other tests may have swapped the
    # entry in sys.modules, which `import a.b.c as x` would not follow.
    task = importlib.import_module("chat.background.task")

    saved = []

    def _save(sid, uid, text):
        saved.append((sid, uid, text))
        return True

    monkeypatch.setattr(task, "_append_block_message", _save)
    return guardrail_block, task, saved


class FakeWorkflow:
    def __init__(self, last_state=None):
        self._last_state = last_state

    def _get_state_attr(self, state, attr, default=None):
        return getattr(state, attr, default)


def run(main_chatbot, state, websocket, wf=None):
    sent = []

    async def send(frame):
        sent.append(frame)

    asyncio.run(main_chatbot.say_guardrail_block(wf or FakeWorkflow(), state, websocket, "user-1", send))
    return sent


def test_a_blocked_web_message_gets_a_reply_and_it_is_saved(chatbot):
    main_chatbot, task, saved = chatbot
    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=True)
    sent = run(main_chatbot, state, object())
    assert sent == [{"type": "message", "session_id": "sess-1",
                     "data": {"text": task._GUARDRAIL_USER_MSG, "is_chunk": False, "is_complete": True}}]
    assert saved == [("sess-1", "user-1", task._GUARDRAIL_USER_MSG)]


def test_the_block_is_also_read_from_the_workflows_last_state(chatbot):
    main_chatbot, _, saved = chatbot
    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=False)
    wf = FakeWorkflow(SimpleNamespace(guardrail_blocked=True))
    assert len(run(main_chatbot, state, object(), wf)) == 1
    assert len(saved) == 1


def test_an_answered_message_gets_nothing_extra(chatbot):
    main_chatbot, _, saved = chatbot
    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=False)
    assert run(main_chatbot, state, object()) == []
    assert saved == []


def test_background_chats_are_left_to_their_own_reply(chatbot):
    main_chatbot, _, saved = chatbot
    from chat.background.background_websocket import BackgroundWebSocket

    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=True)
    assert run(main_chatbot, state, BackgroundWebSocket()) == []
    assert saved == []


def test_a_failed_send_still_saves_the_reply(chatbot):
    main_chatbot, _, saved = chatbot

    async def send(frame):
        raise ConnectionError("socket closed")

    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=True)
    asyncio.run(main_chatbot.say_guardrail_block(FakeWorkflow(), state, object(), "user-1", send))
    assert len(saved) == 1


def test_a_failed_save_is_tried_again_and_the_reply_still_goes_out(chatbot, monkeypatch):
    main_chatbot, task, _ = chatbot
    tries = []
    monkeypatch.setattr(task, "_append_block_message", lambda *a: tries.append(a) and False)
    state = SimpleNamespace(session_id="sess-1", guardrail_blocked=True)
    assert len(run(main_chatbot, state, object())) == 1
    assert len(tries) == 2
