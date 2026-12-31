"""A question asked in Slack about an investigation fails on its own account: the
investigation's findings are not failed with it, and the next question waiting in
the chat starts only after this run has been cleaned up.

The task's own function is called (tests/chat/task_functions.py).
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from tests.chat.task_functions import task_function


class _SoftLimit(Exception):
    pass


@pytest.fixture
def failing_run(monkeypatch):
    """Run the task with a failure of *error* before the agent starts; returns what happened, in order."""
    task = importlib.import_module("chat.background.task")
    body = task_function(task, "run_background_chat")
    events = []

    monkeypatch.setattr(sys.modules["celery.exceptions"], "SoftTimeLimitExceeded", _SoftLimit, raising=False)
    monkeypatch.setattr(sys.modules["celery_config"], "_prewarm_ready", MagicMock(), raising=False)

    cursor = MagicMock()
    cursor.rowcount = 0
    cursor.execute.side_effect = lambda sql, params=None: events.append("cleanup") if "status = 'failed'" in sql else None
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")

    stubs = {
        "_remember_reply_target": lambda *a, **k: None,
        # Its own tests are in tests/auth; here it would ask a real database for u1.
        "_refuse_a_removed_owner": lambda *a, **k: None,
        "_update_session_status": lambda sid, status, user_id=None: events.append(f"session {status}"),
        "_mark_inflight_findings_failed": lambda inc, uid, reason: events.append("findings failed"),
        "_summarize_unfinished_investigation": lambda *a, **k: task.UNSUMMARIZED,
        "_end_unsummarized_run": lambda *a, **k: events.append("investigation failed"),
        "_send_response_to_slack": lambda *a, **k: events.append("error sent"),
    }
    for name, fn in stubs.items():
        monkeypatch.setattr(task, name, fn)

    from utils.notifications import text_turns
    monkeypatch.setattr(text_turns, "done", lambda session, turn, **k: events.append(f"next question after {turn}"))
    current = {"turn": "t1"}
    monkeypatch.setattr(task, "_turn_is_over", lambda session, user, turn: turn not in (None, current["turn"]))

    def _fake(name, **attrs):
        mod = ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        monkeypatch.setitem(sys.modules, name, mod)

    _fake("services.actions.monitor_fixer", is_fixer=lambda meta: False, fixer_finished=lambda *a: None)
    _fake("utils.notifications.dispatcher", notify_investigation_failed=lambda *a, **k: None)

    def _run(error, trigger_metadata, send_notifications=False):
        def _fails(*a, **k):
            raise error

        _fake("utils.auth.connector_access", run_access=_fails,
              push_connector_access=lambda a: None, pop_connector_access=lambda t: None)
        this = MagicMock()
        this.request.id = "task-1"
        result = body(this, user_id="u1", session_id="s1", initial_message="why?",
                      trigger_metadata=trigger_metadata, incident_id="inc-1",
                      send_notifications=send_notifications)
        return result, events

    _run.current = current
    return _run


@pytest.mark.parametrize("error", [RuntimeError("model down"), _SoftLimit()], ids=["error", "time limit"])
def test_a_failed_question_leaves_the_investigations_findings_alone(failing_run, error):
    result, events = failing_run(error, {"source": "slack", "turn": "t1"})

    assert result["status"] == "failed"
    assert "findings failed" not in events
    assert "investigation failed" not in events
    assert "error sent" in events  # the question is still answered for


@pytest.mark.parametrize("error", [RuntimeError("model down"), _SoftLimit()], ids=["error", "time limit"])
def test_a_failed_investigation_still_fails_its_findings(failing_run, error):
    _, events = failing_run(error, {"source": "grafana"}, send_notifications=True)

    assert "findings failed" in events
    assert "investigation failed" in events
    assert not any(e.startswith("next question") for e in events)  # no queue of questions to move


def test_the_next_question_starts_after_the_failed_one_is_cleaned_up(failing_run):
    """Starting it reopens the chat. Started sooner, the failed run's cleanup took
    the reopened chat for its own and marked the new question's run failed."""
    _, events = failing_run(RuntimeError("model down"), {"source": "slack", "turn": "t1"})

    assert events[-1] == "next question after t1"
    assert events.index("cleanup") < events.index("next question after t1")


@pytest.mark.parametrize("source, events_expected", [
    ("slack", ["error sent", "next question after t1"]),
    ("text", ["next question after t1"]),      # a text would arrive twice where the sweep already sent it
])
def test_a_question_whose_turn_is_over_does_not_start_and_is_not_left_thinking(failing_run, source, events_expected):
    """It waited for a worker until the sweep answered for it, or another run in
    its chat failed meanwhile, or its turn was given away: nothing is run or
    failed, its own message says so, and only its own turn is ended."""
    failing_run.current["turn"] = "t2"

    result, events = failing_run(RuntimeError("never reached"), {"source": source, "turn": "t1"})

    assert result == {"session_id": "s1", "status": "superseded", "error": None}
    assert events == events_expected


def test_a_question_whose_turn_is_over_hands_on_even_if_slack_cannot_be_told(failing_run, monkeypatch):
    task = importlib.import_module("chat.background.task")

    def _down(*a, **k):
        raise ConnectionError("slack down")

    monkeypatch.setattr(task, "_send_response_to_slack", _down)
    failing_run.current["turn"] = "t2"

    result, events = failing_run(RuntimeError("never reached"), {"source": "slack", "turn": "t1"})

    assert result["status"] == "superseded"
    assert events == ["next question after t1"]


def test_a_question_whose_turn_is_over_ends_quietly_when_the_queue_cannot_be_reached(failing_run, monkeypatch):
    from utils.notifications import text_turns

    def _down(session, turn, **k):
        raise ConnectionError("redis down")

    failing_run.current["turn"] = "t2"
    result, events = failing_run(RuntimeError("never reached"), {"source": "slack", "turn": "t1"})
    monkeypatch.setattr(text_turns, "done", _down)
    again, _ = failing_run(RuntimeError("never reached"), {"source": "slack", "turn": "t1"})

    assert again == result


def test_a_run_ends_as_it_did_when_the_next_question_cannot_be_started(failing_run, monkeypatch):
    """Redis going down at the hand-over is not the run's failure: the sweep restarts the chat."""
    from utils.notifications import text_turns

    def _down(session, turn, **k):
        raise ConnectionError("redis down")

    result, events = failing_run(RuntimeError("model down"), {"source": "slack", "turn": "t1"})
    monkeypatch.setattr(text_turns, "done", _down)
    again, _ = failing_run(RuntimeError("model down"), {"source": "slack", "turn": "t1"})

    assert again == result
    assert again["status"] == "failed"


@pytest.mark.parametrize("still_in_progress", [True, False])
def test_a_run_ended_by_the_last_resort_cleanup_saves_its_queued_alerts(failing_run, monkeypatch, still_in_progress):
    """A run refused before it starts leaves through that cleanup alone, which sets
    the chat failed itself. Alerts queued for the run had no other way into the chat."""
    task = importlib.import_module("chat.background.task")
    saved = []
    monkeypatch.setattr(task, "_save_queued_alerts", lambda user, session: saved.append((user, session)))
    monkeypatch.setattr(task, "_propagate_suggestion_status", lambda *a: None)
    cursor = task.db_pool.get_admin_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1 if still_in_progress else 0

    failing_run(RuntimeError("refused"), {"source": "grafana"}, send_notifications=True)

    assert saved == ([("u1", "s1")] if still_in_progress else [])


@pytest.mark.parametrize("result, said", [
    ({"answer_saved": True, "slack_sent_early": True}, []),
    ({"answer_saved": False, "slack_sent_early": False}, ["hit an error"]),
])
def test_a_text_gets_its_answer_once_or_is_told_it_failed(failing_run, monkeypatch, result, said):
    task = importlib.import_module("chat.background.task")
    sent, kept = [], []
    monkeypatch.setattr("utils.notifications.text_turns.gather", lambda *_a: [])
    monkeypatch.setattr("utils.notifications.text_recipients.remember", lambda key, *_a: kept.append(key))

    async def ran(*_a, **_k):
        return {"workflow_succeeded": True, **result}

    monkeypatch.setattr(task, "_execute_background_chat", ran)
    monkeypatch.setattr(task, "_send_response_to_text", lambda *a, force_text=None, **k: sent.append(force_text) or True)
    task_function(task, "run_background_chat")(
        MagicMock(), user_id="u1", session_id="s1", initial_message="status?",
        trigger_metadata={"source": "text", "phone": "+1", "turn": "t1"}, send_notifications=False)
    assert len(sent) == len(said) and all(words in text for words, text in zip(said, sent))
    assert "aurora:save_hash:s1" in kept    # an answer in the last one's words is remembered too
