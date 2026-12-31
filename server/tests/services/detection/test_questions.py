"""A monitor that is a question.

It has no command at all: what is tested here is what may be saved and what
the look is told.
"""

from datetime import datetime, timezone

import pytest

from services.detection import questions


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

def _hold(monkeypatch, verdicts, seen=({"command": "cloud_exec: aws logs filter-log-events", "output": "7"},), status="problem"):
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


@pytest.mark.parametrize("status", ["ok", "problem"])
def test_a_look_that_ran_nothing_cannot_say_ok_or_problem(monkeypatch, status):
    _finding, results = _hold(monkeypatch, [[]], seen=(), status=status)
    assert "have not run anything" in results[0]


def test_a_look_that_ran_nothing_may_say_it_could_not_tell(monkeypatch):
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


def _checked(monkeypatch, status, person_present=False):
    """What the proof check is handed for an answer with *status*: (statement, evidence call)."""
    from chat.backend.agent.tools import detection_question_tool as tool

    handed = {}

    def _evidence(*_a, **asked):
        handed["asked"] = asked
        return [{"command": "cloud_exec: " + "x" * 9000, "output": "7"}]

    def _unsupported(stated, seen, *_a, **_k):
        handed["stated"], handed["seen"] = stated, seen
        return []

    monkeypatch.setattr(tool.chat_proof, "evidence", _evidence)
    monkeypatch.setattr(tool.chat_proof, "unsupported", _unsupported)
    monkeypatch.setattr(tool, "_person_present", lambda: person_present)
    finding = {"status": status, "answer": "Every delivery completed.", "evidence": "deliveries 40, failed 0"}
    assert tool._hold_to_evidence("u", "o", "session-9", tool.ANSWER_TOOL, finding) is None
    return tool, handed



def test_with_a_person_in_the_conversation_only_what_ran_just_now_counts(monkeypatch):
    tool, handed = _checked(monkeypatch, "ok", person_present=True)
    assert handed["asked"]["within_minutes"] == tool._JUST_NOW_MINUTES
    _tool, handed = _checked(monkeypatch, "ok")
    assert handed["asked"]["within_minutes"] == tool._ONE_LOOK_MINUTES


def test_every_result_the_check_reads_fits_in_what_it_is_given(monkeypatch):
    from services.detection import chat_proof

    tool, handed = _checked(monkeypatch, "ok")
    assert len(handed["seen"][0]["command"]) == tool._COMMAND_CHARS
    fullest = [{"command": "c" * tool._COMMAND_CHARS, "output": "o" * tool._STEP_CHARS}] * chat_proof._MAX_STEPS
    shown = chat_proof._render(fullest, tool._EVIDENCE_CHARS)
    assert shown.count("$ ") == chat_proof._MAX_STEPS


def test_only_results_from_the_asked_for_minutes_are_read():
    from services.detection import chat_proof

    ran = []

    class _Cursor:
        def execute(self, sql, params):
            ran.append((sql, params))

        def fetchall(self):
            return []

    chat_proof._steps(_Cursor(), "org", "session", "answer_monitor_question", within_minutes=30)
    sql, params = ran[0]
    assert "started_at >= NOW()" in sql
    assert params == ("org", "session", "answer_monitor_question", 30, 30, chat_proof._MAX_STEPS)
    chat_proof._steps(_Cursor(), "org", "session")
    assert ran[1][1][3:5] == (None, None)


def test_the_warning_is_kept_when_the_evidence_is_already_full():
    from chat.backend.agent.tools import detection_question_tool as tool

    finding = {"evidence": "n" * questions.MAX_EVIDENCE_CHARS}
    tool._note(finding, tool._NOT_CHECKED)
    assert finding["evidence"].endswith(tool._NOT_CHECKED)
    assert len(finding["evidence"]) <= questions.MAX_EVIDENCE_CHARS
    short = {"evidence": "deliveries 40"}
    tool._note(short, tool._NOT_CHECKED)
    assert short["evidence"] == "deliveries 40\n" + tool._NOT_CHECKED


def test_a_look_that_used_its_chances_keeps_that_count_when_other_looks_start(monkeypatch):
    from chat.backend.agent.tools import detection_question_tool as tool

    missing = ["One customer got no reviews."]
    monkeypatch.setattr(tool.chat_proof, "evidence", lambda *_a, **_k: [{"command": "c", "output": "7"}])
    monkeypatch.setattr(tool.chat_proof, "unsupported", lambda *_a, **_k: list(missing))
    monkeypatch.setattr(tool, "_SENT_BACK_KEPT", 3)
    tool._sent_back.clear()

    def _answer(session):
        finding = {"status": "problem", "answer": "One customer got no reviews.", "evidence": ""}
        return tool._hold_to_evidence("u", "o", session, tool.ANSWER_TOOL, finding)

    for session in ("old-1", "old-2"):
        assert _answer(session) is not None
    assert _answer("mine") is not None and _answer("mine") is not None
    # A fourth look starts. The oldest count goes, not this look's.
    assert _answer("new") is not None
    assert tool._sent_back.get("mine") == tool._PROOF_CHECKS
    assert "old-1" not in tool._sent_back
    # So its third answer stands, as the rule says, and it is not sent back again.
    assert _answer("mine") is None


class _Recorder:
    """A cursor that keeps what was run and answers from a list, in turn."""

    def __init__(self, answers=()):
        self.ran, self._answers, self.rowcount = [], list(answers), 1

    def execute(self, sql, params=None):
        self.ran.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self._answers.pop(0) if self._answers else None

    def fetchall(self):
        return self._answers.pop(0) if self._answers else []


def test_new_words_take_the_question_away_from_a_look_that_is_running():
    cursor = _Recorder([("q-1",)])
    saved = questions.save(cursor, "org", "user", title="Reviews", question="Is review working for all?",
                           interval_seconds=86400, priority="medium", origin={"kind": "person"})
    assert saved == ("q-1", False)
    # One save at a time for the org, before anything is read.
    assert "pg_advisory_xact_lock" in cursor.ran[0][0]
    reword, params = cursor.ran[2]
    assert "running_session_id = CASE WHEN question = %s THEN running_session_id END" in reword
    assert "running_since = CASE WHEN question = %s THEN running_since END" in reword
    assert params[:3] == ("Is review working for all?",) * 3


def test_a_look_that_answered_while_the_list_was_read_is_not_closed_as_unanswered(monkeypatch):
    from datetime import datetime, timezone

    since = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
    # Listed as running with a finished session, then found no longer held by it.
    cursor = _Recorder([[("q-1", "session-1", since, "completed", False, False)], None])
    recorded = []
    monkeypatch.setattr(questions, "record_answer", lambda *a, **_k: recorded.append(a))
    assert questions.settle(cursor, "org") == 0
    assert recorded == []
    held, params = cursor.ran[1]
    assert "running_session_id = %s AND running_since = %s FOR UPDATE" in held
    assert params == ("org", "q-1", "session-1", since)


def test_an_incident_is_linked_only_to_the_problem_it_was_opened_for():
    cursor = _Recorder()
    questions.set_incident(cursor, "q-1", "run-1", "inc-1")
    run, question = cursor.ran
    assert run[0].startswith("UPDATE detection_question_runs SET incident_id")
    assert "problem_since IS NOT NULL" in question[0] and "r.created_at >= q.problem_since" in question[0]
    assert question[1] == ("inc-1", "q-1", "run-1")


class _Connection:
    def __init__(self, log):
        self.log, self.cur = log, _Recorder()

    def __enter__(self):
        return self

    def __exit__(self, *_failed):
        return False

    def cursor(self):
        return self

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")

    def execute(self, *_a, **_k):
        pass


def _save_tool(monkeypatch, log, record_answer, incident=None):
    from chat.backend.agent.tools import detection_question_tool as tool
    from services.detection import requests

    monkeypatch.setattr(tool, "checks_enabled", lambda: True)
    monkeypatch.setattr(tool, "_may_write", lambda _u: True)
    monkeypatch.setattr(tool, "_monitor_request", lambda: "")
    monkeypatch.setattr(tool, "_person_present", lambda: True)
    monkeypatch.setattr(tool, "set_rls_context", lambda *_a, **_k: "org")
    monkeypatch.setattr(tool, "_hold_to_evidence", lambda *_a, **_k: None)
    monkeypatch.setattr(requests, "_name_of", lambda _u: "Sam")
    monkeypatch.setattr(tool.db_pool, "get_admin_connection", lambda: _Connection(log))
    monkeypatch.setattr(tool.questions, "save", lambda *_a, **_k: (log.append("save") or ("q-1", True)))
    monkeypatch.setattr(tool.questions, "get", lambda *_a, **_k: _question(id="q-1"))
    monkeypatch.setattr(tool.questions, "record_answer", record_answer)
    monkeypatch.setattr(tool.questions, "set_incident", lambda *_a, **_k: log.append("link"))
    monkeypatch.setattr(tool.questions, "open_incident", lambda *_a, **_k: (log.append("open") or incident))
    return tool.save_monitor_question(
        title="Reviews", question="Is pull request review working for every customer?",
        status="problem", answer="One customer got no reviews.", evidence="events 154, reviews 0",
        user_id="user", session_id="session-1",
    )


def test_a_question_and_its_first_answer_are_kept_together_or_not_at_all(monkeypatch):
    import json

    log = []

    def _fails(*_a, **_k):
        raise RuntimeError("the database went away")

    said = json.loads(_save_tool(monkeypatch, log, _fails))
    assert said == {"error": "Failed to save the question."}
    # Saved and never committed: the question does not stay behind without an answer.
    # (The rollback before it only ends the read that found the organisation.)
    assert log == ["rollback", "save"]


def test_the_incident_is_opened_after_the_answer_is_committed_and_a_failure_to_open_is_said(monkeypatch):
    import json

    log = []

    def _recorded(*_a, **_k):
        log.append("answer")
        return {"run_id": "run-1", "newly_problem": True}

    said = json.loads(_save_tool(monkeypatch, log, _recorded, incident=None))
    after_save = log[log.index("save"):]
    assert after_save == ["save", "answer", "commit", "open"]
    assert said["status"] == "saved" and said["first_answer"] == "problem"
    # Both are said: how often it is asked, and that the incident is still to come.
    assert "asks this again every day" in said["note"]
    assert "could not be opened" in said["incident_note"]


@pytest.mark.parametrize("by_hand, takes_over, steps", [
    (True, True, ["take_over", "claim"]), (True, False, ["claim"]), (False, False, ["claim"])])
def test_only_a_person_asking_one_question_takes_it_over(monkeypatch, by_hand, takes_over, steps):
    # Not the schedule, and not the icon that asks every question: the question
    # would then run with someone's access unread.
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from services.detection import runner

    order = []

    @contextmanager
    def org_cursor(_user, _org):
        yield MagicMock(), MagicMock()

    monkeypatch.setattr(runner, "_org_cursor", org_cursor)
    monkeypatch.setattr(questions, "take_over", lambda _cur, org, qid, user: order.append(("take_over", org, qid, user)))
    monkeypatch.setattr(questions, "claim", lambda _cur, _org, _qid: order.append(("claim",)))

    assert questions.start_run("org-1", "q-1", "ann", by_hand=by_hand, takes_over=takes_over) == ""
    assert [step[0] for step in order] == steps
    if takes_over:
        assert order[0] == ("take_over", "org-1", "q-1", "ann")


@pytest.mark.parametrize("ids, from_its_row, alone", [
    (["q-1"], True, True), (["q-1", "q-1"], True, True), (["q-1", "q-2"], True, False),
    # The header's icon with one question listed.
    (["q-1"], False, False), (["q-1"], "yes", False)])
def test_the_page_takes_a_question_over_only_when_it_is_asked_from_its_row(monkeypatch, ids, from_its_row, alone):
    from routes.detection import detection_routes

    asked = []
    monkeypatch.setattr(detection_routes, "checks_enabled", lambda: True)
    monkeypatch.setattr(detection_routes, "is_valid_uuid", lambda _id: True)
    monkeypatch.setattr(detection_routes, "get_org_id_from_request", lambda: "org-1")
    monkeypatch.setattr(detection_routes.monitor_questions, "start_run",
                        lambda org, qid, user, by_hand, takes_over: asked.append((qid, by_hand, takes_over)) or "s")
    from flask import Flask

    with Flask(__name__).test_request_context(json={"ids": ids, "take_over": from_its_row}):
        detection_routes.run_questions.__wrapped__("ann")
    assert asked == [(qid, True, alone) for qid in dict.fromkeys(ids)]
