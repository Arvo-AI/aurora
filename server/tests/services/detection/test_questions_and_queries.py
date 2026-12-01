"""A check whose command is a database query, and a monitor that is a question.

The first is a new place a write could get in, so the same cases as for a
shell command are held against it. The second has no command at all: what is
tested here is what may be saved and what the look is told.
"""

from datetime import datetime, timezone

import pytest

from services.detection import questions
from services.detection.execution import is_query, not_a_read
from services.detection.store import normalize_definition


def _query_check(**overrides):
    raw = {
        "name": "reviews started per customer",
        "prediction": "A customer opens pull requests and none is reviewed",
        "asset": "pr-review",
        "pattern": "no-reviews-started",
        "provider": "Postgres",
        "command": "SELECT count(*) FROM deliveries WHERE outcome = 'failed' AND received_at >= '{from}'",
        "assertion": {"expect": "number", "op": "eq", "value": 0},
        "interval_seconds": 900,
        "window_seconds": 900,
    }
    raw.update(overrides)
    return raw


def test_a_query_check_is_accepted_without_a_target():
    definition, problem = normalize_definition(_query_check())
    assert problem == ""
    assert definition["provider"] == "postgres"
    assert definition["window_seconds"] == 900


@pytest.mark.parametrize("command", [
    "DELETE FROM deliveries WHERE received_at < now()",
    "SELECT 1; DROP TABLE deliveries",
    "WITH gone AS (DELETE FROM deliveries RETURNING *) SELECT count(*) FROM gone",
    "SELECT pg_sleep(600)",
    # A shell command is not a query.
    "kubectl get pods -n checkout --no-headers",
])
def test_a_query_check_that_is_not_one_read_is_refused(command):
    definition, problem = normalize_definition(_query_check(command=command, window_seconds=0))
    assert definition is None
    assert problem.startswith("command is not a read-only query")


def test_a_query_is_not_held_to_the_shell_rules_and_a_shell_command_is_not_a_query():
    # `SELECT ...` is not a program the shell classifier knows: it must be
    # judged as a statement, and only for the database provider.
    assert is_query("postgres") and not is_query("aws") and not is_query("onprem_kubectl")
    assert not_a_read("postgres", "SELECT count(*) FROM deliveries") == ""
    assert not_a_read("postgres", "UPDATE deliveries SET status = 'x'") != ""
    assert not_a_read("aws", "SELECT count(*) FROM deliveries") != ""


# ---- questions ------------------------------------------------------------------

def test_what_may_be_saved_as_a_question():
    ok = ("Reviews reach every customer", "Is pull request review working for every customer?", 86400, "high")
    assert questions.definition_problem(*ok) == ""
    assert "title" in questions.definition_problem("", ok[1], ok[2], ok[3])
    assert "question" in questions.definition_problem(ok[0], "short", ok[2], ok[3])
    # An investigation every minute is not a schedule anyone meant to ask for.
    assert "interval" in questions.definition_problem(ok[0], ok[1], 60, ok[3])
    assert "interval" in questions.definition_problem(ok[0], ok[1], True, ok[3])
    assert "priority" in questions.definition_problem(ok[0], ok[1], ok[2], "urgent")


def test_text_is_cleaned_to_what_the_page_can_show():
    assert questions.clean_line("  two\n lines\tand  spaces ", 50) == "two lines and spaces"
    assert questions.clean_line(None, 50) == ""
    assert questions.clean_block(" a  b \n\n  c ", 50) == "a b\nc"
    assert len(questions.clean_block("x" * 5000, questions.MAX_ANSWER_CHARS)) == questions.MAX_ANSWER_CHARS


def _question(**overrides):
    question = {
        "id": "4f0f7a6e-1a39-4ad1-b6b1-0d1a2f3e4c5b", "title": "Reviews reach every customer",
        "question": "Is pull request review working for every customer that opens pull requests?",
        "priority": "high", "last_status": None, "last_answer": None, "last_evidence": None,
        "last_run_at": None, "problem_since": None,
    }
    question.update(overrides)
    return question


def test_the_look_is_given_the_question_its_id_and_nothing_to_repeat_the_first_time():
    text = questions.prompt(_question())
    assert "Is pull request review working for every customer" in text
    assert '"4f0f7a6e-1a39-4ad1-b6b1-0d1a2f3e4c5b"' in text
    assert "This is the first time." in text
    assert "answer_monitor_question" in text


def test_the_look_is_told_what_was_found_last_time_and_that_a_problem_is_standing():
    at = datetime(2026, 11, 21, 16, 0, tzinfo=timezone.utc)
    text = questions.prompt(_question(
        last_status="problem", last_answer="One customer got no reviews.", last_evidence="events 154, reviews 0",
        last_run_at=at, problem_since=at,
    ))
    assert "Nov 21 16:00 UTC: PROBLEM. One customer got no reviews." in text
    assert "events 154, reviews 0" in text
    assert "A problem has been standing since Nov 21 16:00 UTC" in text
    assert "Look again; do not repeat it." in text


def test_an_incident_is_described_from_the_question_and_what_was_found():
    text = questions.incident_description(_question(), "One customer got no reviews.", "events 154, reviews 0")
    assert "<standing_question>" in text and "One customer got no reviews." in text
    assert "events 154, reviews 0" in text


# ---- an answer is held to what the look saw ---------------------------------------

def _hold(monkeypatch, verdicts, seen=({"command": "query_postgres: select", "output": "7"},), status="problem"):
    """Run the evidence hold with the proof check answering from *verdicts*, in turn."""
    from chat.backend.agent.tools import detection_question_tool as tool

    answers = iter(verdicts)
    monkeypatch.setattr(tool.chat_proof, "evidence", lambda *_a, **_k: list(seen))
    monkeypatch.setattr(tool.chat_proof, "unsupported", lambda *_a, **_k: next(answers))
    tool._sent_back.clear()
    finding = {"status": status, "answer": "One customer got no reviews.", "evidence": "events 154, reviews 0"}
    results = [tool._hold_to_evidence("u", "o", "session-1", tool.ANSWER_TOOL, finding) for _ in verdicts]
    return finding, results


def test_an_answer_its_tools_show_is_recorded_as_given(monkeypatch):
    finding, results = _hold(monkeypatch, [[]])
    assert results == [None]
    assert finding["evidence"] == "events 154, reviews 0"


def test_a_look_that_ran_nothing_cannot_say_ok_or_problem(monkeypatch):
    finding, results = _hold(monkeypatch, [[]], seen=())
    assert "have not run anything" in results[0]
    _finding, results = _hold(monkeypatch, [[]], seen=(), status="unknown")
    assert results == [None]


def test_a_look_is_sent_back_twice_and_then_its_answer_stands_with_what_was_not_shown(monkeypatch):
    import json

    missing = ["One customer got no reviews."]
    finding, results = _hold(monkeypatch, [missing, missing, missing])
    assert json.loads(results[0])["not_shown"] == missing
    assert json.loads(results[1])["not_shown"] == missing
    # The third time it is recorded: the status is the look's, and the reader is told.
    assert results[2] is None
    assert finding["status"] == "problem"
    assert "Not confirmed by what Aurora looked at:\n- One customer got no reviews." in finding["evidence"]


def test_a_check_that_gave_no_answer_does_not_count_against_the_look(monkeypatch):
    from services.detection import chat_proof

    finding, results = _hold(monkeypatch, [chat_proof._UNREADABLE])
    assert results == [None]
    assert finding["status"] == "problem"
    assert "could not be checked" in finding["evidence"]
