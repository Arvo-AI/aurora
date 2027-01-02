"""The end-of-turn save of a web chat, when a background run added its result meanwhile.

A run that answers later (setting up monitors) appends its result to the chat it was asked in,
marked late_reply, whenever it ends: also while the next turn is being answered, or before the
turn that started it has been saved.
"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

ASK = {"sender": "user", "text": "tell me when my services go down"}
STARTED = {"sender": "bot", "text": "I started looking."}
RESULT = {"sender": "bot", "text": "I set up 2 monitors", "late_reply": True}
PODS = {"sender": "user", "text": "how many pods run?"}
TWELVE = {"sender": "bot", "text": "12 pods"}


@pytest.fixture
def save(monkeypatch):
    """_append_new_turn_ui_messages over a chat that holds *stored*: returns what it writes back."""
    from utils.db import connection_pool

    # The module as it is, with only what builds the agent graph stubbed (as test_workflow_thinking_isolation does).
    for name, attr in [
        ("chat.backend.agent.agent", "Agent"),
        ("chat.backend.agent.utils.safe_memory_saver", "SafeMemorySaver"),
        ("chat.backend.agent.utils.llm_context_manager", "LLMContextManager"),
        ("chat.backend.agent.utils.chat_context_manager", "ChatContextManager"),
        ("chat.backend.agent.utils.tool_context_capture", "ToolContextCapture"),
        ("guardrails.input_rail", "check_input"),
    ]:
        stub = ModuleType(name)
        setattr(stub, attr, MagicMock())
        monkeypatch.setitem(sys.modules, name, stub)
    path = Path(__file__).resolve().parents[2] / "chat/backend/agent/workflow.py"
    spec = importlib.util.spec_from_file_location("_late_reply_test_workflow", path)
    workflow_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow_module)
    Workflow = workflow_module.Workflow

    def run(stored, turn):
        written = []

        class Cursor:
            def execute(self, sql, params=()):
                if sql.lstrip().startswith("UPDATE"):
                    written.append(json.loads(params[0]))

            def fetchone(self):
                return (json.loads(json.dumps(stored)),)

        class Conn:
            def cursor(self):
                return Cursor()

            def commit(self):
                pass

        @contextmanager
        def connection():
            yield Conn()

        monkeypatch.setattr(connection_pool.db_pool, "get_user_connection", connection)
        monkeypatch.setattr(workflow_module, "set_rls_context", lambda *a, **k: "org-1")
        assert Workflow._append_new_turn_ui_messages(None, "chat-1", "user-1", json.loads(json.dumps(turn))) is True
        return [(m["sender"], m["text"]) for m in written[0]], [m.get("message_number") for m in written[0]]

    return run


def _said(*messages):
    return [(m["sender"], m["text"]) for m in messages]


def test_a_result_that_came_while_the_next_question_was_answered_does_not_save_the_question_twice(save):
    said, numbers = save([ASK, STARTED, PODS, RESULT], [PODS, TWELVE])
    assert said == _said(ASK, STARTED, PODS, TWELVE, RESULT)
    assert numbers[-2:] == [4, 5]


def test_a_result_that_came_before_its_own_turn_was_saved_ends_up_below_the_message_that_started_it(save):
    said, _ = save([ASK, RESULT], [ASK, STARTED])
    assert said == _said(ASK, STARTED, RESULT)


def test_a_result_that_was_there_before_the_turn_began_stays_where_it_is(save):
    # A turn whose question was not saved on receipt: the result is older than the question.
    said, _ = save([ASK, STARTED, RESULT], [PODS, TWELVE])
    assert said == _said(ASK, STARTED, RESULT, PODS, TWELVE)


def test_a_turn_with_no_result_meanwhile_is_saved_as_before(save):
    said, numbers = save([ASK], [ASK, STARTED])
    assert said == _said(ASK, STARTED)
    assert numbers[-1] == 2



def test_the_answer_sent_to_slack_or_by_text_is_the_turn_s_and_not_a_result_added_meanwhile():
    from chat.background import task

    # As the save above leaves it: the result below the turn's answer.
    assert task._newest_answer([ASK, STARTED, PODS, TWELVE, RESULT], True) == "12 pods"
    # A turn that saved no answer has none, whatever a background run added.
    assert task._newest_answer([ASK, STARTED, PODS, RESULT], True) is None
