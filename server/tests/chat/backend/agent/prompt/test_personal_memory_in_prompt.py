"""The prompt the workflow builds carries a person's notes only in a chat of
their own: through the real builder, with the notes and the chat check stubbed."""

from types import SimpleNamespace

import pytest

from chat.backend.agent.prompt import composer
from services.memory import personal

NOTE = "SENTINEL-7f3a prefers short answers"


@pytest.fixture
def prompt_for(monkeypatch):
    monkeypatch.setattr(composer, "build_memory_index", lambda _uid: "ORG INDEX")
    monkeypatch.setattr(personal, "build_personal_memory", lambda _uid: NOTE)
    monkeypatch.setattr(personal, "own_private_chat", lambda _uid, session: session == "own-chat")
    monkeypatch.setattr("utils.auth.connector_access.describe_caller", lambda _uid: "")

    def build(session_id, is_background=False, source=None):
        from utils.cloud import cloud_utils

        state = SimpleNamespace(user_id="alice", session_id=session_id, is_background=is_background,
                                trigger_source=source, rca_context=None, model="anthropic/claude")
        tokens = (cloud_utils._state_var.set(state), cloud_utils._session_id_var.set(session_id))
        try:
            return composer.build_prompt_segments(None, "ask", False, state=state).knowledge_base_memory
        finally:
            cloud_utils._state_var.reset(tokens[0])
            cloud_utils._session_id_var.reset(tokens[1])

    return build


def test_a_persons_own_chat_gets_their_notes_beside_the_org_index(prompt_for):
    assert prompt_for("own-chat") == f"ORG INDEX\n\n{NOTE}"


@pytest.mark.parametrize("session_id,is_background", [
    ("incident-chat", False),   # a chat other people read and continue
    ("own-chat", True),         # a run Aurora made in the background
])
def test_no_other_run_gets_them(prompt_for, session_id, is_background):
    assert prompt_for(session_id, is_background) == "ORG INDEX"


def test_a_question_by_text_gets_them_too(prompt_for):
    assert prompt_for("own-chat", True, "text") == f"ORG INDEX\n\n{NOTE}"
    assert prompt_for("own-chat", True, "slack") == "ORG INDEX"


def test_a_failure_reading_the_notes_keeps_the_org_index(prompt_for, monkeypatch):
    monkeypatch.setattr(personal, "build_personal_memory", lambda _uid: 1 / 0)
    assert prompt_for("own-chat") == "ORG INDEX"
