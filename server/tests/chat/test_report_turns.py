"""Reports of one incident are written one at a time, a refused one keeps the
report before it, and a report written after a follow-up is told that the
reviewed conclusion is the earlier one.

Celery is a stub in CI, so the task itself cannot be called: everything it does
is in plain functions: the turn-taking is a decorator, and the report is the
function it wraps.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest

import chat.background.summarization as summarization
from tests.chat.task_functions import task_function

KEY = summarization._REWRITING % "inc-1"


class _Redis:
    def __init__(self, held=None):
        self.keys = dict(held or {})
        self.expiry = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key], self.expiry[key] = value, ex
        return True

    def get(self, key):
        return self.keys.get(key)

    def delete(self, key):
        self.keys.pop(key, None)


def _registered():
    """The function the task was made from: the turn-taking around the report."""
    return task_function(summarization, "generate_incident_summary_from_chat")


def _report(task, incident_id, user_id, session_id, **options):
    """The report itself, without the turn-taking around it."""
    return _registered().__wrapped__(task, incident_id, user_id, session_id, **options)


@pytest.fixture
def turns(monkeypatch):
    """(redis, the calls the report got, the task): the report is replaced, see turns.write."""
    redis, written, task = _Redis(), [], MagicMock()
    task.request.retries = 1
    monkeypatch.setattr(summarization, "get_redis_client", lambda: redis)

    def _body(task_, incident_id, user_id, session_id, **options):
        written.append({"args": (incident_id, user_id, session_id), "options": options,
                        "held": dict(redis.keys), "task": task_})
        return {"incident_id": incident_id, "status": "success"}

    task.body = _body
    return redis, written, task


def _write(task, **options):
    return summarization._one_report_at_a_time(task.body)(task, "inc-1", "u1", "s1", **options)


def test_a_report_is_held_while_it_is_written_and_handed_on_after(turns):
    redis, written, task = turns

    assert _write(task, announce_completion=False)["status"] == "success"

    [call] = written
    assert call["args"] == ("inc-1", "u1", "s1")
    assert call["options"] == {"announce_completion": False}
    assert call["task"] is task  # the body retries through the task
    assert list(call["held"]) == [KEY]
    # A worker that dies holds it no longer than a report may take.
    assert redis.expiry[KEY] == summarization._REWRITE_SECONDS
    assert redis.keys == {}
    task.apply_async.assert_not_called()


def test_a_second_report_waits_for_the_one_being_written(turns):
    redis, written, task = turns
    redis.keys[KEY] = "the-other"

    result = _write(task, announce_completion=False, access_as="viewer")

    assert result == {"incident_id": "inc-1", "status": "waiting"}
    assert written == []
    task.apply_async.assert_called_once_with(
        kwargs={"incident_id": "inc-1", "user_id": "u1", "session_id": "s1",
                "announce_completion": False, "access_as": "viewer"},
        # The same attempt, asked again: waiting neither uses up a retry nor adds any.
        countdown=summarization._REWRITE_WAIT_SECONDS, retries=1,
    )
    assert redis.keys == {KEY: "the-other"}  # the other one's, still


def test_a_report_that_cannot_be_asked_again_is_not_written_beside_the_other(turns):
    redis, written, task = turns
    redis.keys[KEY] = "the-other"
    task.apply_async.side_effect = ConnectionError("broker down")

    with pytest.raises(ConnectionError):
        _write(task)
    assert written == []
    assert redis.keys == {KEY: "the-other"}


def test_a_report_that_fails_hands_on_too(turns):
    redis, _, task = turns

    def _fails(*a, **k):
        raise RuntimeError("model down")

    task.body = _fails
    with pytest.raises(RuntimeError):
        _write(task)
    assert redis.keys == {}


def test_a_report_that_overran_does_not_let_go_of_the_next_ones_hold(turns):
    redis, _, task = turns

    def _overruns(*a, **k):
        redis.keys[KEY] = "the-next"  # this one's hold ran out and the next took it
        return {"status": "success"}

    task.body = _overruns
    _write(task)
    assert redis.keys == {KEY: "the-next"}


class _Down:
    def set(self, *a, **k):
        raise ConnectionError("redis down")


@pytest.mark.parametrize("client", [None, _Down()], ids=["no redis", "redis down"])
def test_without_redis_the_report_is_written_anyway(turns, monkeypatch, client):
    _, written, task = turns
    monkeypatch.setattr(summarization, "get_redis_client", lambda: client)

    assert _write(task)["status"] == "success"
    assert len(written) == 1
    task.apply_async.assert_not_called()


def test_a_report_is_kept_when_its_hold_cannot_be_let_go(turns):
    redis, _, task = turns

    def _gone(key):
        raise ConnectionError("redis down")

    redis.get = _gone
    # The hold then runs out by itself; the report that was written is the result.
    assert _write(task)["status"] == "success"


# --- the report itself ---------------------------------------------------------


@pytest.fixture
def refused(monkeypatch):
    """The org may not call the model now."""
    import utils.auth.stateless_auth as auth
    import utils.hooks as hooks

    monkeypatch.setattr(hooks, "get_hook", lambda name: lambda org, user: (False, "limit reached"))
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda user_id: "org-1")
    kept = []
    monkeypatch.setattr(summarization, "_keep_earlier_report",
                        lambda incident_id, user_id, **how: kept.append((incident_id, user_id, how)))
    return kept


@pytest.mark.parametrize("has_report, kept", [
    (True, [("inc-1", "u1", {"announce": False})]),
    (False, []),
])
def test_a_refused_rewrite_gives_the_incident_back_its_report(monkeypatch, refused, has_report, kept):
    """Whoever asked for the rewrite set the incident to 'summarizing'. Left there,
    its RCA could be neither posted nor carried on."""
    monkeypatch.setattr(summarization, "_has_completed_report", lambda incident_id, user_id: has_report)

    result = _report(MagicMock(), "inc-1", "u1", "s1", announce_completion=False)

    assert result == {"incident_id": "inc-1", "status": "hook_blocked", "error": "limit reached"}
    assert refused == kept


def _conclusion_pool(monkeypatch, row):
    cursor = MagicMock()
    cursor.fetchone.return_value = row
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(summarization, "db_pool", pool)
    monkeypatch.setattr(summarization, "set_rls_context", lambda *a, **k: "org-1")


def test_a_follow_up_is_told_the_reviewed_conclusion_came_before_it(monkeypatch):
    """Told the conclusion overrules the notes, the report kept the first root
    cause after a follow-up had found another."""
    _conclusion_pool(monkeypatch, ("Root cause: the cache.",))

    first = summarization._fetch_reviewed_conclusion("u1", "inc-1", "s1")
    after = summarization._fetch_reviewed_conclusion("u1", "inc-1", "s1", follow_up=True)

    assert first == summarization._REVIEWED_CONCLUSION_HEADER + "Root cause: the cache."
    assert after == summarization._EARLIER_CONCLUSION_HEADER + "Root cause: the cache."
    assert "follow that evidence" in after
    assert "follow that evidence" not in first


def test_no_reviewed_conclusion_adds_nothing_to_a_follow_up(monkeypatch):
    _conclusion_pool(monkeypatch, None)
    assert summarization._fetch_reviewed_conclusion("u1", "inc-1", "s1", follow_up=True) == ""


class _Reached(BaseException):
    """Stops the report where the conclusion is read."""


@pytest.mark.parametrize("options, follow_up", [
    ({"announce_completion": False}, True),                 # a follow-up's rewrite
    ({"finishes_rca": True}, False),                        # the RCA's own report
    ({"unfinished_reason": "time_limit"}, False),           # the RCA, stopped early
], ids=["follow-up", "rca", "stopped rca"])
def test_only_a_follow_ups_report_reads_the_conclusion_as_the_earlier_one(monkeypatch, options, follow_up):
    import utils.auth.stateless_auth as auth
    import utils.hooks as hooks

    monkeypatch.setattr(sys.modules["celery.exceptions"], "SoftTimeLimitExceeded",
                        type("SoftTimeLimitExceeded", (Exception,), {}), raising=False)
    monkeypatch.setattr(hooks, "get_hook", lambda name: lambda org, user: (True, None))
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(summarization, "_fetch_incident_basics", lambda *a, **k: {"access_as": None})
    monkeypatch.setattr(summarization, "_read_unfinished_state", lambda *a: (None, 0))
    monkeypatch.setattr(summarization, "CitationExtractor", MagicMock())
    monkeypatch.setattr(summarization, "_fetch_chat_transcript", lambda **k: None)
    monkeypatch.setattr(summarization, "_fetch_fix_suggestions", lambda incident_id: [])
    monkeypatch.setattr(summarization, "_fetch_agent_reasoning", lambda *a: "")
    asked = []

    def _conclusion(user_id, incident_id, session_id, follow_up=False):
        asked.append(follow_up)
        raise _Reached()

    monkeypatch.setattr(summarization, "_fetch_reviewed_conclusion", _conclusion)
    with pytest.raises(_Reached):
        _report(MagicMock(), "inc-1", "u1", "s1", **options)
    assert asked == [follow_up]


def test_the_task_itself_takes_turns(turns):
    redis, _, task = turns
    redis.keys[KEY] = "the-other"

    assert _registered()(task, "inc-1", "u1", "s1", finishes_rca=True) == {"incident_id": "inc-1", "status": "waiting"}
    task.apply_async.assert_called_once()


def test_the_report_is_written_ahead_of_a_backlog():
    """An incident says "summarizing" until its report is written, and the sweep
    calls a report failed that nobody wrote in time: waiting behind the default
    queue, it was. Read from the file, since the suite runs without Celery."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "celery_config.py").read_text()
    routes = next(node.value for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.keyword) and node.arg == "task_routes")

    routes = ast.literal_eval(routes)
    assert routes["chat.background.generate_incident_summary_from_chat"] == {"queue": "high"}
    # Nor may a person wait behind it to hear that something broke.
    assert routes["chat.background.generate_incident_summary"] == {"queue": "high"}
    assert routes["tasks.slack_source_reply.retry_due"] == {"queue": "high"}
