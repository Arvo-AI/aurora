"""The two tools of a monitor that is a question (services/detection/questions.py).

save_monitor_question    A person asked Aurora to keep an eye on something that no
                         single command and number can show. Aurora saves the
                         question, with what it found just now as the first answer.
answer_monitor_question  How a scheduled look into a question says what it found.
                         It only works from inside the session started for that
                         question, so no other conversation can answer one or
                         get an incident opened through it.

"ok" and "problem" count only from a look that ran something. Every statement
in an answer is then held against what its tools returned
(services/detection/chat_proof.py), and the look is sent back, twice, to say
only what they show. What it still says after that stands, with the
statements that were not shown listed under it. When the check itself cannot
answer (no model call allowed, or a reply that cannot be read), the answer
stands unchecked and says so. A person reads an answer on the Monitoring page,
and a problem gets an RCA of its own, so a statement too many costs less here
than a customer nobody was told about.
"""

import json
import logging
from typing import Dict, Optional, Tuple

from pydantic import BaseModel, Field

from chat.backend.agent.tools.detection_check_tool import (
    _NO_ORG_CTX,
    _NO_USER_CTX,
    _NOT_ALLOWED,
    _OFF,
    _may_write,
    _monitor_request,
    _person_present,
)
from services.detection import chat_proof, checks_enabled, checks_run, questions
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.validation import is_valid_uuid

logger = logging.getLogger(__name__)

_LOG = "[DetectionQuestionTool]"
SAVE_TOOL = "save_monitor_question"
ANSWER_TOOL = "answer_monitor_question"

# How many times a look may be sent back to say less.
_PROOF_CHECKS = 2
# A look into a question runs for minutes and reads tables of counts. The check
# is given every result it reads in full (a step's output is stored up to 10,240
# characters), not the short tail that is enough for a look into a chat report.
# There is room for all of them at that size: a result left out for space, and
# then ruled on, would have its own count called "not shown".
_STEP_CHARS = 10_240
_COMMAND_CHARS = 2_000
_EVIDENCE_CHARS = chat_proof._MAX_STEPS * (_STEP_CHARS + _COMMAND_CHARS + 16)
# "What was found just now." With a person in the conversation, that conversation
# can be days old, and a count from an earlier part of it does not show how
# things are now. A look nobody is in is one turn, stopped inside the longer time.
_JUST_NOW_MINUTES = 30
_ONE_LOOK_MINUTES = questions._GIVEN_UP_AFTER_MINUTES
_NOT_SHOWN_HEAD = "Not confirmed by what Aurora looked at:"
_NOT_CHECKED = "(These statements could not be checked against what Aurora looked at this time.)"
_NOT_THIS_SESSION = "This session is not looking into a question with that id."
_NOBODY_ASKED = json.dumps({"error": (
    "A standing question is saved only when a person asks for one, because every answer costs "
    "an investigation. Save a check instead, or say what you would ask."
)})

# Chances used, per session. A look runs in one worker process from start to
# end, so this does not need to outlive it.
_sent_back: Dict[str, int] = {}
_SENT_BACK_KEPT = 500

_STATUS_FIELD = (
    "'ok' (you looked and it is working for everyone it should be), 'problem' (it is not working "
    "for someone and you saw it: a customer who stopped getting the result while still sending "
    "work is a problem even when a rule explains it) or 'unknown' (you could not see the outcome "
    "at all)."
)
_ANSWER_FIELD = (
    "One to three plain sentences a founder can read: what is true now, for whom, since when. "
    "No commands and no table or column names."
)
_EVIDENCE_FIELD = "The numbers you saw, one line per fact, exactly as your tools returned them."
_ASSET_FIELD = "For a problem: the bare name of the affected service, or of the customer it is failing for."
_TITLE_FIELD = "For a problem: a short incident title."


class SaveMonitorQuestionArgs(BaseModel):
    title: str = Field(description=(
        "A few plain words for the list, e.g. 'Pull request review works for every customer'."
    ))
    question: str = Field(description=(
        "The standing question in full, so that a colleague reading it in a month knows what to "
        "look at: what should be happening, for whom, and what would count as not working."
    ))
    status: str = Field(description="What you found just now: " + _STATUS_FIELD)
    answer: str = Field(description=_ANSWER_FIELD)
    evidence: str = Field(default="", description=_EVIDENCE_FIELD)
    interval_seconds: int = Field(default=questions.DEFAULT_INTERVAL_SECONDS, description=(
        "How often to ask again, in seconds. A day (86400) unless the person said otherwise or "
        "the thing can break and matter within hours. Never under 900."
    ))
    priority: str = Field(default="medium", description="critical, high, medium or low.")
    asset: str = Field(default="", description=_ASSET_FIELD)
    incident_title: str = Field(default="", description=_TITLE_FIELD)


class AnswerMonitorQuestionArgs(BaseModel):
    question_id: str = Field(description="The question id you were given.")
    status: str = Field(description=_STATUS_FIELD)
    answer: str = Field(description=_ANSWER_FIELD)
    evidence: str = Field(default="", description=_EVIDENCE_FIELD)
    asset: str = Field(default="", description=_ASSET_FIELD)
    incident_title: str = Field(default="", description=_TITLE_FIELD)


def _error(message: str) -> str:
    return json.dumps({"error": message})


def _finding(status: str, answer: str, evidence: str) -> Tuple[Optional[dict], str]:
    """The cleaned finding, or (None, why it is refused)."""
    status = (status or "").strip().lower()
    if status not in questions.STATUSES:
        return None, "status must be one of: " + ", ".join(questions.STATUSES)
    answer = questions.clean_block(answer, questions.MAX_ANSWER_CHARS)
    if not answer:
        return None, "answer is required: say what is true now, in plain words."
    return {
        "status": status, "answer": answer,
        "evidence": questions.clean_block(evidence, questions.MAX_EVIDENCE_CHARS),
    }, ""


def _hold_to_evidence(user_id: str, org_id: str, session_id: str, tool_name: str,
                      finding: dict) -> Optional[str]:
    """Hold *finding* against what this session's tools returned.

    Returns an error for the look to act on, or None when the finding may be
    recorded. The check is an editor, not a veto: the look is sent back, twice,
    to say only what its tools show. What it still says after that stands, and
    the statements that were not shown are listed under it, so whoever reads
    the answer knows which parts to trust. A look that ran nothing is the one
    thing refused outright.
    """
    recent = _JUST_NOW_MINUTES if _person_present() else _ONE_LOOK_MINUTES
    seen = chat_proof.evidence(user_id, org_id, session_id, answer_tool=tool_name,
                               step_chars=_STEP_CHARS, within_minutes=recent)
    if not seen:
        # "I could not find out" needs nothing to show it. Anything else does.
        if finding["status"] == questions.STATUS_UNKNOWN:
            return None
        return _error(
            "You have not run anything in the last %d minutes that returned a result, so nothing "
            "shows this as it is now. Look at the systems with your read-only tools, then call %s "
            "again." % (recent, tool_name)
        )
    for step in seen:
        step["command"] = step["command"][:_COMMAND_CHARS]
    stated = finding["answer"] + ("\n" + finding["evidence"] if finding["evidence"] else "")
    missing = chat_proof.unsupported(stated, seen, user_id, evidence_chars=_EVIDENCE_CHARS)
    if not missing:
        _sent_back.pop(session_id, None)
        return None
    if missing == chat_proof._UNREADABLE:
        # The check itself gave no answer. That is not the look overstating anything.
        _note(finding, _NOT_CHECKED)
        return None
    used = _sent_back.get(session_id, 0)
    if used < _PROOF_CHECKS:
        if session_id not in _sent_back and len(_sent_back) >= _SENT_BACK_KEPT:
            # The oldest goes, not all of them: a look that has used its chances
            # must not get them back because another look started.
            _sent_back.pop(next(iter(_sent_back)))
        _sent_back[session_id] = used + 1
        return json.dumps({
            "error": "Not recorded yet. These statements are not shown by the output of the tools you "
                     "ran. Run what would show them, or call %s again saying only what that "
                     "output shows, with counts and times as they were returned. What is read: "
                     "your latest %d results, from the last %d minutes."
                     % (tool_name, chat_proof._MAX_STEPS, recent),
            "not_shown": missing,
        })
    _sent_back.pop(session_id, None)
    _note(finding, "%s\n%s" % (_NOT_SHOWN_HEAD, "\n".join("- " + item for item in missing)))
    return None


def _note(finding: dict, text: str) -> None:
    """Add a line under what the look rested on.

    The line tells a reader which parts to trust. When the two do not fit, it
    is what the look wrote that gives up the room.
    """
    text = text[:questions.MAX_EVIDENCE_CHARS]
    kept = finding["evidence"][:max(0, questions.MAX_EVIDENCE_CHARS - len(text) - 1)].rstrip()
    finding["evidence"] = ("%s\n%s" % (kept, text)).strip()


def _write(cursor, org_id: str, session_id: str, question_id: str, finding: dict,
           tied_to_session: bool) -> Optional[Tuple[dict, dict]]:
    """Write the answer on *cursor*, for the caller to commit: (question, outcome).
    None when the question is not this session's to answer."""
    question = (questions.under_investigation(cursor, org_id, question_id, session_id)
                if tied_to_session else questions.get(cursor, org_id, question_id))
    if question is None:
        return None
    outcome = questions.record_answer(
        cursor, org_id, question, session_id, finding["status"], finding["answer"], finding["evidence"],
    )
    return question, outcome


def _after_recording(user_id: str, org_id: str, question: dict, outcome: dict, finding: dict,
                     asset: str, incident_title: str) -> dict:
    """What the look is told, once the incident is opened when a problem is new.

    Called with the answer committed and no transaction open: opening an
    incident takes seconds and starts an investigation of its own.
    """
    result = {"status": finding["status"], "recorded": True}
    if not outcome["newly_problem"]:
        return result
    incident_id = questions.open_incident(
        question, user_id, org_id, outcome["run_id"], finding["answer"], finding["evidence"],
        questions.clean_line(asset, 120), questions.clean_line(incident_title, 200),
        by_person=_person_present(),
    )
    if not incident_id:
        result["incident_note"] = "The incident could not be opened right now. Aurora will try again shortly."
        return result
    result["incident_id"] = incident_id
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG)
            questions.set_incident(cursor, question["id"], outcome["run_id"], incident_id)
            conn.commit()
    except Exception:
        # The answer is recorded and the incident is open. The scheduler links
        # them on its next pass (questions.awaiting_incident finds the same one).
        logger.exception("%s Could not link an incident to its question", _LOG)
    return result


def answer_monitor_question(question_id: str, status: str, answer: str, evidence: str = "",
                            asset: str = "", incident_title: str = "",
                            user_id: str | None = None, session_id: str | None = None, **_kwargs) -> str:
    """Record what a scheduled look into a standing question found."""
    if not user_id or not session_id:
        return _NO_USER_CTX
    if not checks_run():
        return _OFF
    if not is_valid_uuid(question_id):
        return _error(_NOT_THIS_SESSION)
    finding, refused = _finding(status, answer, evidence)
    if finding is None:
        return _error(refused)
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix=_LOG)
            if not org_id:
                return _NO_ORG_CTX
            tied = questions.under_investigation(cursor, org_id, question_id, session_id) is not None
            conn.rollback()
        if not tied:
            return _error(_NOT_THIS_SESSION)
        sent_back = _hold_to_evidence(user_id, org_id, session_id, ANSWER_TOOL, finding)
        if sent_back:
            return sent_back
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG)
            written = _write(cursor, org_id, session_id, question_id, finding, True)
            if written is None:
                conn.rollback()
                return _error(_NOT_THIS_SESSION)
            conn.commit()
        return json.dumps(_after_recording(user_id, org_id, *written, finding, asset, incident_title))
    except Exception:
        logger.exception("%s Failed to record an answer", _LOG)
        return _error("Failed to record the answer.")


def save_monitor_question(title: str, question: str, status: str, answer: str, evidence: str = "",
                          interval_seconds: int = questions.DEFAULT_INTERVAL_SECONDS,
                          priority: str = "medium", asset: str = "", incident_title: str = "",
                          user_id: str | None = None, session_id: str | None = None, **_kwargs) -> str:
    """Save a standing question for a person who asked, with what was found just now."""
    if not user_id or not session_id:
        return _NO_USER_CTX
    if not checks_enabled():
        return _OFF
    if not _may_write(user_id):
        return _NOT_ALLOWED
    request_id = _monitor_request()
    if not (request_id or _person_present()):
        return _NOBODY_ASKED

    title = questions.clean_line(title, questions.MAX_TITLE_CHARS)
    asked = questions.clean_line(question, questions.MAX_QUESTION_CHARS + 1)
    priority = (priority or "medium").strip().lower()
    refused = questions.definition_problem(title, asked, interval_seconds, priority)
    if refused:
        return _error(refused)
    finding, refused = _finding(status, answer, evidence)
    if finding is None:
        return _error(refused)

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix=_LOG)
            conn.rollback()
        if not org_id:
            return _NO_ORG_CTX
        sent_back = _hold_to_evidence(user_id, org_id, session_id, SAVE_TOOL, finding)
        if sent_back:
            return sent_back

        from services.detection.requests import _name_of

        origin = {"kind": "person", "ref": _name_of(user_id) or "a person"}
        if request_id:
            origin["request"] = request_id
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG)
            try:
                question_id, created = questions.save(
                    cursor, org_id, user_id, title=title, question=asked,
                    interval_seconds=interval_seconds, priority=priority, origin=origin,
                )
            except questions.TooMany:
                conn.rollback()
                return _error(
                    "This organisation already asks %d standing questions, the most it may. "
                    "One has to be deleted first." % questions.MAX_LIVE_PER_ORG)
            # One transaction: a question kept without its first answer would be
            # on the page with nothing under it, after the person was told it failed.
            written = _write(cursor, org_id, session_id, question_id, finding, False)
            if written is None:
                conn.rollback()
                return _error("Failed to save the question.")
            conn.commit()
        result = _after_recording(user_id, org_id, *written, finding, asset, incident_title)
        result.update(
            status="saved", question_id=question_id, created=created, first_answer=finding["status"],
            note="Aurora asks this again every %s by looking, and opens an incident the first time "
                 "the answer is a problem." % _every(interval_seconds),
        )
        result.pop("recorded", None)
        return json.dumps(result)
    except Exception:
        logger.exception("%s Failed to save a question", _LOG)
        return _error("Failed to save the question.")


def _every(seconds: int) -> str:
    if seconds % 86400 == 0:
        days = seconds // 86400
        return "day" if days == 1 else "%d days" % days
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return "hour" if hours == 1 else "%d hours" % hours
    return "%d minutes" % max(1, seconds // 60)
