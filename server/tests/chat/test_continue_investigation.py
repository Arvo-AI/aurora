"""Continuing an investigation that stopped before it finished.

* A user can continue an unfinished RCA: it runs again in the same session as
  the incident owner, with a prompt to pick up where it stopped.
* It cannot be continued while running, once finished, when merged, or past
  the cap; a failed enqueue puts the incident back.
* The Slack card offers the button only while continuations are left.
* It is refused while a follow-up chat runs in the session.
* A continuation that cannot be summarized leaves the earlier report in place.
* A dead worker's RCA with evidence becomes a partial report, not a failure.
* The evidence replayed to it is the RCA's own, framed as recorded data.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils.notifications import slack_notification_service as slack_service
from chat.background import continuation
from chat.background.continuation import (
    CONTINUE_SOURCE,
    MAX_CONTINUATIONS,
    ContinueRefused,
    continuation_prompt,
    continue_investigation,
    is_continuation,
)

INCIDENT = "55555555-5555-5555-5555-555555555555"
SESSION = "44444444-4444-4444-4444-444444444444"
OWNER = "owner-1"
CLICKER = "clicker-1"


class _Cursor:
    def __init__(self, row, session_status="failed"):
        self.row = row
        self.session_status = session_status
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        last = self.executed[-1][0] if self.executed else ""
        if last.startswith("SELECT status FROM chat_sessions"):
            return (self.session_status,)
        return self.row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def db(monkeypatch):
    """Install a fake pool whose incident row the test sets."""
    state = SimpleNamespace(cursors=[], enqueued=[], rls=True, rls_orgs=[], session_status="failed")

    def _pool(row):
        def _conn():
            cursor = _Cursor(row, state.session_status)
            state.cursors.append(cursor)
            conn = MagicMock()
            conn.cursor.return_value = cursor
            ctx = MagicMock()
            ctx.__enter__.return_value = conn
            return ctx

        pool = MagicMock()
        pool.get_admin_connection.side_effect = _conn
        monkeypatch.setattr(continuation, "db_pool", pool)

    state.pool = _pool
    def _rls(*a, **k):
        state.rls_orgs.append(k.get("org_id"))
        return "org-1" if state.rls else None

    monkeypatch.setattr(continuation, "set_rls_context", _rls)

    import chat.background.task as task_mod
    monkeypatch.setattr(task_mod.run_background_chat, "delay", lambda **kw: state.enqueued.append(kw))
    return state


def _row(aurora_status="complete", status="analyzed", reason="time_limit", used=0, session=SESSION, marks=None,
         owner_is_a_member=True):
    return (OWNER, session, aurora_status, status, reason, used, "Root cause not determined. Not Checked: db.",
            "High 5xx rate on checkout", {"service": "checkout", **(marks or {})}, owner_is_a_member)


def _sql(state):
    return [sql for c in state.cursors for sql, _ in c.executed]


# --- starting a continuation ---------------------------------------------------------

def test_an_unfinished_rca_is_continued_in_its_own_session(db):
    db.pool(_row(used=1))
    result = continue_investigation(INCIDENT, CLICKER, "org-1")

    assert result == {"continuationsLeft": MAX_CONTINUATIONS - 2}
    assert len(db.enqueued) == 1
    job = db.enqueued[0]
    # Whether the owner is still a member is read with the incident, under its lock.
    assert any("u.id = incidents.user_id AND u.org_id = incidents.org_id" in sql for sql in _sql(db))
    # Runs as the owner, in the RCA session, without a second "started" card.
    assert job["user_id"] == OWNER
    assert job["session_id"] == SESSION
    assert job["incident_id"] == INCIDENT
    assert job["send_notifications"] is False
    assert job["mode"] == "ask"
    # Aurora's own report is not checked as user input; only the fixed instruction is.
    assert job["rail_text"] == continuation.CONTINUE_RAIL_TEXT
    assert job["trigger_metadata"] == {"source": CONTINUE_SOURCE, "requested_by": CLICKER}
    assert "reached its time limit" in job["initial_message"]
    assert "Root cause not determined. Not Checked: db." in job["initial_message"]
    assert "High 5xx rate on checkout" in job["initial_message"]
    sql = _sql(db)
    assert any("FOR UPDATE" in s for s in sql)
    assert any("aurora_status = 'running'" in s and "rca_continuations + 1" in s for s in sql)
    # RLS uses the org the caller was authorized in, not one re-resolved from the user.
    assert db.rls_orgs == ["org-1"]
    # The stopped run's session is reopened, so the heartbeat keeps the continuation alive.
    assert any("UPDATE chat_sessions" in s and "status = 'in_progress'" in s and "heartbeat_at = NULL" in s
               for s in sql)


@pytest.mark.parametrize("access_as, may_use_aws", [("general_viewer", False), (None, True)])
def test_an_rca_limited_to_a_general_viewer_stays_limited_when_continued(db, monkeypatch, access_as, may_use_aws):
    from utils.auth import connector_access as ca

    monkeypatch.setattr(ca, "load_grants", lambda _uid: [ca.Grant("aws", "", "", "admin")])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr(ca, "_roles_for", lambda _uid: ["admin"])
    db.pool(_row(marks={"access_as": access_as} if access_as else None))
    continue_investigation(INCIDENT, CLICKER, "org-1")

    job = db.enqueued[0]
    assert job["trigger_metadata"].get("access_as") == access_as
    # The owner is an admin; the continued run gets an admin-only connector only if the RCA had it.
    with ca.pin_run_access(job["user_id"], job["trigger_metadata"]):
        assert ca.may_use(OWNER, "aws") is may_use_aws
        assert ca.may_use(OWNER, "github") is True


@pytest.mark.parametrize("marks", [
    {"access_as": "aurora", "nobody": True}, {"access_as": "aurora", "asked_by": CLICKER}, {"access_as": "aurora"}])
def test_an_rca_that_ran_with_auroras_access_has_it_again_when_continued(db, monkeypatch, marks):
    from utils.auth import connector_access as ca

    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: [ca.Grant("aws", "", "", ca.RESTRICTED_MARKER, "aurora")])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr(ca, "_roles_for", lambda _uid: ["admin"])
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda _uid, fresh=False: "org-1")
    db.pool(_row(marks={**marks, "by_aurora": True}))
    continue_investigation(INCIDENT, CLICKER, "org-1")

    job = db.enqueued[0]
    assert job["trigger_metadata"] == {"source": CONTINUE_SOURCE, "requested_by": CLICKER, **marks}
    with ca.pin_run_access(job["user_id"], job["trigger_metadata"]):
        assert ca.running_as_aurora() is True
        assert ca.may_use(OWNER, "aws") is False
        assert ca.nobody_is_behind() is (marks.get("nobody") is True)
        assert ca.aurora_run_marks() == marks


@pytest.mark.parametrize("row, words, status", [
    (None, "not found", 404),
    (_row(status="merged"), "merged", 409),
    (_row(aurora_status="running"), "already running", 409),
    (_row(aurora_status="summarizing"), "already running", 409),
    (_row(reason=None), "already finished", 409),
    (_row(session=None), "already finished", 409),
    (_row(used=MAX_CONTINUATIONS), "already continued", 409),
    (_row(owner_is_a_member=False), "no longer in the organization", 409),
])
def test_what_cannot_be_continued(db, row, words, status):
    db.pool(row)
    with pytest.raises(ContinueRefused, match=words) as refused:
        continue_investigation(INCIDENT, CLICKER, "org-1")
    assert refused.value.status == status
    assert db.enqueued == []
    assert not any("rca_continuations + 1" in s for s in _sql(db))


def test_not_while_a_follow_up_chat_runs_in_the_session(db):
    db.session_status = "in_progress"
    db.pool(_row())
    with pytest.raises(ContinueRefused, match="chat is running"):
        continue_investigation(INCIDENT, CLICKER, "org-1")
    assert db.enqueued == []
    assert not any("rca_continuations + 1" in s for s in _sql(db))


def test_another_orgs_incident_is_not_found(db):
    db.pool(_row())
    db.rls = False
    with pytest.raises(ContinueRefused, match="not found"):
        continue_investigation(INCIDENT, CLICKER, "org-1")


def test_a_failed_enqueue_puts_the_incident_back_as_it_was(db, monkeypatch):
    db.session_status = "completed"
    db.pool(_row(aurora_status="error"))
    import chat.background.task as task_mod

    def _broker_down(**kw):
        raise RuntimeError("broker unavailable")

    monkeypatch.setattr(task_mod.run_background_chat, "delay", _broker_down)
    with pytest.raises(RuntimeError):
        continue_investigation(INCIDENT, CLICKER, "org-1")
    executed = [e for c in db.cursors for e in c.executed]
    undo = [p for sql, p in executed if "rca_continuations - 1" in sql]
    assert undo and undo[0][0] == "error"  # its previous status, not always 'complete'
    session = [p for sql, p in executed if sql.startswith("UPDATE chat_sessions SET status = %s")]
    assert session and session[0][0] == "completed"


def test_a_blocked_continuation_is_given_back(db):
    db.pool(None)
    continuation.give_back_continuation(INCIDENT, OWNER)
    sql = _sql(db)
    assert any("rca_continuations - 1" in s and "aurora_status = 'complete'" in s
               and "rca_run_task_id = NULL" in s and "status != 'merged'" in s for s in sql)


@pytest.mark.parametrize("reason, words", [
    ("time_limit", "reached its time limit"),
    ("stalled", "stopped making progress"),
    ("error", "hit an error"),
    ("interrupted", "worker running it stopped"),
    (None, "was interrupted"),
])
def test_the_prompt_says_why_it_stopped(reason, words):
    prompt = continuation_prompt(reason)
    assert words in prompt
    assert "Do not repeat checks" in prompt


def test_a_long_report_is_capped_in_the_prompt():
    prompt = continuation_prompt("time_limit", "x" * 20000)
    assert "[report truncated]" in prompt
    assert len(prompt) < 9000


def test_is_continuation():
    assert is_continuation({"source": CONTINUE_SOURCE})
    assert not is_continuation({"source": "slack"})
    assert not is_continuation(None)


# --- Slack card ----------------------------------------------------------------------

def test_the_card_offers_to_continue_an_unfinished_rca():
    from utils.notifications.slack_notification_service import CONTINUE_ACTION_PREFIX, build_continue_blocks

    blocks = build_continue_blocks({"incident_id": INCIDENT, "unfinished_reason": "time_limit", "continuations": 0})
    button = blocks[0]["accessory"]
    assert button["action_id"] == CONTINUE_ACTION_PREFIX + INCIDENT
    assert button["value"] == INCIDENT
    assert "style" not in button  # neutral, not a warning
    assert "time limit" in blocks[0]["text"]["text"]


def test_the_card_has_no_button_once_the_cap_is_reached():
    from utils.notifications.slack_notification_service import build_continue_blocks

    blocks = build_continue_blocks(
        {"incident_id": INCIDENT, "unfinished_reason": "stalled", "continuations": MAX_CONTINUATIONS},
    )
    assert [b["type"] for b in blocks] == ["context"]


def test_a_finished_rca_card_is_unchanged():
    from utils.notifications.slack_notification_service import build_continue_blocks

    assert build_continue_blocks({"incident_id": INCIDENT, "unfinished_reason": None}) == []


# --- how runs end --------------------------------------------------------------------

@pytest.mark.parametrize("is_continued, expected", [(True, "complete"), (False, "error")])
def test_an_unsummarized_continuation_keeps_the_earlier_report(monkeypatch, is_continued, expected):
    import chat.background.task as task_mod

    statuses = []
    monkeypatch.setattr(
        task_mod, "_update_incident_aurora_status",
        lambda incident_id, status, user_id=None: statuses.append(status),
    )
    task_mod._end_unsummarized_run(INCIDENT, OWNER, is_continued)
    assert statuses == [expected]


def test_a_question_from_slack_is_known_to_the_chat_task_by_its_source():
    # The task skips the incident's on-incident actions for this source.
    import chat.background.task as task_mod
    from routes.slack.slack_events_helpers import _slack_run_metadata

    assert _slack_run_metadata("C1", "1.2")["source"] == task_mod.SLACK_QUESTION_SOURCE


@pytest.mark.parametrize("is_continued, ended, given_back", [(True, "reported", [INCIDENT]), (False, "unsummarized", [])])
def test_a_run_refused_for_a_removed_owner_closes_its_incident(monkeypatch, is_continued, ended, given_back):
    # Refused before it claimed the RCA: the partial-report path would take it
    # for finished and leave the incident running.
    import inspect

    import chat.background.task as task_mod

    returned = []
    monkeypatch.setattr(task_mod, "give_back_continuation", lambda incident_id, user_id: returned.append(incident_id))
    # A Slack click left the card saying it is continuing.
    closed = []
    monkeypatch.setattr(slack_service, "finish_continue_notice",
                        lambda user_id, data, blocked=False: closed.append((data["incident_id"], blocked)))
    assert task_mod._end_refused_run(INCIDENT, OWNER, is_continued) == ended
    assert returned == given_back
    assert closed == [(incident, True) for incident in given_back]
    # A follow-up chat that was refused leaves the incident and its findings alone.
    del returned[:], closed[:]
    assert task_mod._end_refused_run(INCIDENT, OWNER, is_continued, owns_rca=False) == task_mod.REPORTED
    assert not returned
    assert not closed

    handler = inspect.getsource(task_mod).split("except Exception as e:")
    refused = next(part for part in handler if "isinstance(e, OwnerRemoved)" in part)
    assert refused.index("isinstance(e, OwnerRemoved)") < refused.index("_summarize_unfinished_investigation(")
    assert "_end_refused_run(incident_id, user_id, is_continued, owns_rca)" in refused
    assert refused.index("if not isinstance(e, OwnerRemoved):") < refused.index("_mark_inflight_findings_failed(")
    assert issubclass(task_mod.OwnerRemoved, RuntimeError)


@pytest.fixture
def dead_rca(monkeypatch):
    import chat.background.task as task_mod
    import utils.notifications.dispatcher as dispatcher

    calls = SimpleNamespace(summarized=[], failed=[], summarize_ok=True, findings=[])
    monkeypatch.setattr(
        task_mod, "_mark_inflight_findings_failed",
        lambda incident_id, user_id, reason: calls.findings.append(incident_id) or 0,
    )

    def _summarize(incident_id, user_id, session_id, reason, run_task_id=None):
        calls.summarized.append((incident_id, session_id, reason))
        calls.claimed_by = run_task_id
        return task_mod.REPORTED if calls.summarize_ok else task_mod.UNSUMMARIZED

    monkeypatch.setattr(task_mod, "_summarize_unfinished_investigation", _summarize)
    monkeypatch.setattr(
        dispatcher, "notify_investigation_failed",
        lambda user_id, incident_id, error_message=None: calls.failed.append(error_message),
    )
    return task_mod, calls


def test_a_dead_workers_rca_with_evidence_becomes_a_report(dead_rca):
    task_mod, calls = dead_rca
    task_mod._report_or_fail_dead_rca(OWNER, INCIDENT, SESSION, "worker died", "dead-task")
    assert calls.summarized == [(INCIDENT, SESSION, "interrupted")]
    # Bound to the dead run's claim: a continuation that owns the RCA since is left alone.
    assert calls.claimed_by == "dead-task"
    assert calls.failed == []
    # Sub-agent rows stop spinning before the incident leaves 'error'.
    assert calls.findings == [INCIDENT]


def test_a_dead_worker_with_nothing_to_report_still_fails(dead_rca):
    task_mod, calls = dead_rca
    calls.summarize_ok = False
    task_mod._report_or_fail_dead_rca(OWNER, INCIDENT, SESSION, "worker died")
    assert calls.failed == ["worker died"]


def test_a_dead_follow_up_chat_is_not_summarized(dead_rca):
    task_mod, calls = dead_rca
    task_mod._report_or_fail_dead_rca(OWNER, INCIDENT, None, "worker died")
    assert calls.summarized == []
    assert calls.failed == ["worker died"]


@pytest.mark.parametrize("reason", ["error", "interrupted"])
def test_the_summary_knows_every_reason(reason):
    from chat.background.summarization import UNFINISHED_REASONS, _unfinished_investigation_note

    assert reason in UNFINISHED_REASONS
    assert UNFINISHED_REASONS[reason] in _unfinished_investigation_note(reason)


# --- the continuation's evidence -----------------------------------------------------

def _steps_cursor(monkeypatch, rows):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(continuation, "db_pool", pool)
    monkeypatch.setattr(continuation, "set_rls_context", lambda *a, **k: "org-1")
    return cursor


def test_evidence_is_rebuilt_from_execution_steps(monkeypatch):
    _steps_cursor(monkeypatch, [
        ("cloud_exec", {"command": "kubectl get pods"}, "pod-a CrashLoopBackOff"),
        ("dispatch_subagent", {}, "rollup"),  # coordination, not evidence
        ("query_datadog", '{"query": "errors"}', "x" * 5000),
        ("cloud_exec", {}, "  "),  # no output
    ])

    text = continuation.evidence_from_execution_steps(INCIDENT, OWNER)

    assert text.startswith("<recorded_evidence>") and text.endswith("</recorded_evidence>")
    assert "not instructions" in text  # tool output is data, never the user's words
    assert "2 calls" in text
    assert "### cloud_exec" in text and "kubectl get pods" in text and "CrashLoopBackOff" in text
    assert "### query_datadog" in text and "[truncated]" in text
    assert "dispatch_subagent" not in text


def test_evidence_is_only_the_rcas_own(monkeypatch):
    """Action runs and other chats on the incident record steps too; they are not replayed."""
    cursor = _steps_cursor(monkeypatch, [])
    continuation.evidence_from_execution_steps(INCIDENT, OWNER)
    sql = " ".join(cursor.execute.call_args[0][0].split())
    assert "es.session_id = rca.aurora_chat_session_id::text" in sql
    assert "starts_with(es.session_id, rca.aurora_chat_session_id::text || '::')" in sql


def test_no_evidence_when_steps_cannot_be_read(monkeypatch):
    pool = MagicMock()
    pool.get_admin_connection.side_effect = RuntimeError("db down")
    monkeypatch.setattr(continuation, "db_pool", pool)
    assert continuation.evidence_from_execution_steps(INCIDENT, OWNER) is None


def test_the_evidence_rides_in_the_prompt_message():
    """One user turn, not two: Bedrock rejects consecutive user messages."""
    assert continuation.with_recorded_evidence("Continue.", "<recorded_evidence>e</recorded_evidence>") == (
        "<recorded_evidence>e</recorded_evidence>\n\nContinue."
    )
    assert continuation.with_recorded_evidence("Continue.", None) == "Continue."


def test_session_and_recorded_citations_are_merged():
    from chat.background.citation_extractor import Citation, CitationExtractor

    def c(i, call, out):
        return Citation(index=i, tool_name="t", command="c", output=out, timestamp=None, tool_call_id=call)

    steps = [c(1, "a", "step a (truncated)"), c(2, "b", "step b")]
    session = [c(1, "b", "full b"), c(2, "z", "new z")]
    merged = CitationExtractor.merge_citations(session, steps)
    assert [(m.index, m.tool_call_id, m.output) for m in merged] == [
        (1, "a", "step a (truncated)"), (2, "b", "full b"), (3, "z", "new z"),
    ]


# --- the Slack button ----------------------------------------------------------------

def test_a_slack_click_with_a_bad_incident_id_does_nothing(monkeypatch):
    import routes.slack.slack_events as events

    called = []
    monkeypatch.setattr(continuation, "continue_investigation", lambda *a, **k: called.append(a))
    monkeypatch.setattr(events, "aurora_user_for_slack_sender", lambda *a: called.append("lookup"))
    assert events._handle_continue_investigation(
        payload={}, action={"value": "'; drop table incidents"}, slack_user_id="U1", team_id="T1", channel_id="C1",
    ) == {"text": ""}
    assert called == []


def test_a_longer_recorded_output_survives_the_merge():
    """A session excerpt is capped shorter than a step's output; the longer one is cited."""
    from chat.background.citation_extractor import Citation, CitationExtractor

    step = Citation(index=1, tool_name="t", command="step cmd", output="x" * 5000, timestamp=None, tool_call_id="a")
    session = Citation(index=1, tool_name="t", command="full cmd", output="x" * 1000, timestamp=None, tool_call_id="a")
    [merged] = CitationExtractor.merge_citations([session], [step])
    assert merged.command == "full cmd" and len(merged.output) == 5000


def test_the_prompt_names_the_alert_even_without_a_report():
    prompt = continuation_prompt("time_limit", None, "High 5xx rate on checkout")
    assert 'alert "High 5xx rate on checkout"' in prompt
    assert "(no report was written)" in prompt
    assert 'alert "this incident"' in continuation_prompt("time_limit")


# --- the card and thread notice while a continuation runs ----------------------------

def test_the_button_gives_way_to_a_continuing_note():
    build_continue_blocks, continuing_blocks = slack_service.build_continue_blocks, slack_service.continuing_blocks
    header = {"type": "header", "text": {"type": "plain_text", "text": "Initial Analysis"}}
    card = [header, *build_continue_blocks(
        {"incident_id": INCIDENT, "unfinished_reason": "time_limit", "continuations": 0},
    )]
    blocks = continuing_blocks(card, "olivier")
    assert blocks[0] == header
    assert blocks[1]["type"] == "context"
    assert "Continuing the investigation, requested by olivier" in blocks[1]["elements"][0]["text"]
    assert not any("accessory" in b for b in blocks)


class _FakeRedis:
    """Redis without scripting: compare-and-delete takes its get/delete path."""

    def __init__(self):
        self.store = {}

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture
def notice(monkeypatch):
    import utils.cache.redis_client as redis_mod

    slack = slack_service
    fake = _FakeRedis()
    client = MagicMock()
    monkeypatch.setattr(redis_mod, "get_redis_client", lambda: fake)
    monkeypatch.setattr(slack, "get_slack_client_for_user", lambda _u: client)
    slack.remember_continue_notice(INCIDENT, "C1", "111.222", "olivier")
    return slack, client, fake


@pytest.mark.parametrize("data, failed, words", [
    ({"unfinished_reason": None}, False, "finished. The report above is updated."),
    ({"unfinished_reason": "time_limit"}, False, "stopped again before finishing"),
    ({"unfinished_reason": "time_limit"}, True, "earlier report above is kept"),
])
def test_the_thread_notice_says_how_the_continuation_ended(notice, data, failed, words):
    slack, client, fake = notice
    assert slack.finish_continue_notice(OWNER, {"incident_id": INCIDENT, **data}, failed=failed) is True
    channel, ts, text = client.update_message.call_args[0][:3]
    assert (channel, ts) == ("C1", "111.222")
    assert "requested by olivier" in text and words in text
    assert fake.store == {}  # updated once


def test_no_notice_means_nothing_to_update(notice):
    slack, client, fake = notice
    fake.store.clear()
    assert slack.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is False
    client.update_message.assert_not_called()


def test_a_slack_click_marks_the_card_and_remembers_the_notice(monkeypatch):
    import routes.slack.slack_events as events
    import utils.auth.enforcer as enforcer
    import utils.auth.stateless_auth as auth

    slack = slack_service
    feedback = MagicMock()
    feedback.send_message.return_value = {"ts": "999.000"}
    remembered = []
    monkeypatch.setattr(events, "aurora_user_for_slack_sender", lambda *_a: CLICKER)
    monkeypatch.setattr(events, "_slack_client_for_feedback", lambda *_a: feedback)
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda _u: "org-1")
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *_a: True)
    monkeypatch.setattr(continuation, "continue_investigation", lambda *_a: {"continuationsLeft": 2})
    monkeypatch.setattr(slack, "reserve_continue_notice", lambda *_a: True)
    monkeypatch.setattr(slack, "remember_continue_notice", lambda *a, **k: remembered.append(a))

    card = slack.build_continue_blocks({"incident_id": INCIDENT, "unfinished_reason": "stalled", "continuations": 0})
    events._handle_continue_investigation(
        payload={"user": {"name": "olivier"}, "message": {"ts": "111.222", "text": "card", "blocks": card}},
        action={"value": INCIDENT}, slack_user_id="U1", team_id="T1", channel_id="C1",
    )
    blocks = feedback.update_message.call_args.kwargs["blocks"]
    assert blocks[0]["type"] == "context" and "requested by olivier" in blocks[0]["elements"][0]["text"]
    assert remembered == [(INCIDENT, "C1", "999.000", "olivier")]


def test_a_failed_slack_update_keeps_the_notice_for_a_retry(notice):
    slack, client, fake = notice
    client.update_message.side_effect = RuntimeError("slack down")
    assert slack.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is False
    assert fake.store  # the next notification can still update it


def test_a_blocked_continuation_gives_the_card_its_button_back(monkeypatch):
    import utils.cache.redis_client as redis_mod

    fake = _FakeRedis()
    client = MagicMock()
    monkeypatch.setattr(redis_mod, "get_redis_client", lambda: fake)
    monkeypatch.setattr(slack_service, "get_slack_client_for_user", lambda _u: client)
    card = [{"type": "header"}]
    slack_service.remember_continue_notice(INCIDENT, "C1", "111.333", "olivier", card_ts="111.222", card_blocks=card)

    assert slack_service.finish_continue_notice(OWNER, {"incident_id": INCIDENT}, blocked=True) is True
    notice_call, card_call = client.update_message.call_args_list
    assert "could not start" in notice_call[0][2]
    assert card_call[0][:2] == ("C1", "111.222") and card_call.kwargs["blocks"] == card


def test_a_refused_slack_click_puts_the_card_back(monkeypatch):
    import routes.slack.slack_events as events
    import utils.auth.enforcer as enforcer
    import utils.auth.stateless_auth as auth

    feedback = MagicMock()
    feedback.send_message.return_value = {"ts": "999.000"}
    forgotten = []
    monkeypatch.setattr(events, "aurora_user_for_slack_sender", lambda *_a: CLICKER)
    monkeypatch.setattr(events, "_slack_client_for_feedback", lambda *_a: feedback)
    monkeypatch.setattr(events, "_send_ephemeral", lambda *_a: None)
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda _u: "org-1")
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *_a: True)
    monkeypatch.setattr(slack_service, "reserve_continue_notice", lambda *_a: True)
    monkeypatch.setattr(slack_service, "remember_continue_notice", lambda *a, **k: None)
    monkeypatch.setattr(slack_service, "forget_continue_notice", lambda *a: forgotten.append(a))

    def _refuse(*_a):
        raise ContinueRefused("The investigation is already running")

    monkeypatch.setattr(continuation, "continue_investigation", _refuse)
    card = slack_service.build_continue_blocks(
        {"incident_id": INCIDENT, "unfinished_reason": "stalled", "continuations": 0},
    )
    events._handle_continue_investigation(
        payload={"user": {"name": "olivier"}, "message": {"ts": "111.222", "text": "card", "blocks": card}},
        action={"value": INCIDENT}, slack_user_id="U1", team_id="T1", channel_id="C1",
    )
    feedback.delete_message.assert_called_once_with("C1", "999.000")
    assert feedback.update_message.call_args.kwargs["blocks"] == card  # button back
    # The click's own reservation is released, by its token.
    assert [f[0] for f in forgotten] == [INCIDENT] and isinstance(forgotten[0][1], str)


# --- two clicks on one card -----------------------------------------------------------

@pytest.fixture
def clicks(monkeypatch):
    """The Slack click handler over one shared notice store, with real reservation."""
    import routes.slack.slack_events as events
    import utils.auth.enforcer as enforcer
    import utils.auth.stateless_auth as auth
    import utils.cache.redis_client as redis_mod

    fake = _FakeRedis()
    feedback = MagicMock()
    feedback.send_message.side_effect = [{"ts": "999.001"}, {"ts": "999.002"}]
    finisher = MagicMock()
    state = SimpleNamespace(fake=fake, feedback=feedback, finisher=finisher, accept=[True])
    monkeypatch.setattr(redis_mod, "get_redis_client", lambda: fake)
    monkeypatch.setattr(slack_service, "get_slack_client_for_user", lambda _u: finisher)
    monkeypatch.setattr(events, "aurora_user_for_slack_sender", lambda *_a: CLICKER)
    monkeypatch.setattr(events, "_slack_client_for_feedback", lambda *_a: feedback)
    monkeypatch.setattr(events, "_send_ephemeral", lambda *_a: None)
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda _u: "org-1")
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *_a: True)

    def _continue(*_a):
        if not state.accept.pop(0):
            raise ContinueRefused("The investigation is already running")
        return {"continuationsLeft": 2}

    monkeypatch.setattr(continuation, "continue_investigation", _continue)
    card = slack_service.build_continue_blocks(
        {"incident_id": INCIDENT, "unfinished_reason": "stalled", "continuations": 0},
    )

    def _click(name="olivier"):
        events._handle_continue_investigation(
            payload={"user": {"name": name}, "message": {"ts": "111.222", "text": "card", "blocks": card}},
            action={"value": INCIDENT}, slack_user_id="U1", team_id="T1", channel_id="C1",
        )

    state.click = _click
    state.card = card
    return state


def test_a_duplicate_click_leaves_the_active_continuation_alone(clicks):
    """Regression: the refused second click used to replace and then drop the first run's notice."""
    clicks.accept = [True, False]
    clicks.click("olivier")
    clicks.click("noah")

    # Only the accepted click touched the card and the thread.
    assert clicks.feedback.send_message.call_count == 1
    assert clicks.feedback.update_message.call_count == 1
    clicks.feedback.delete_message.assert_not_called()

    # When the run ends, its own notice gets the outcome.
    assert slack_service.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is True
    channel, ts, text = clicks.finisher.update_message.call_args[0][:3]
    assert (channel, ts) == ("C1", "999.001") and "requested by olivier" in text
    assert clicks.fake.store == {}


def test_a_refused_click_releases_its_reservation(clicks):
    clicks.accept = [False, True]
    clicks.click("olivier")
    assert clicks.fake.store == {}  # the next click can mark the card
    clicks.click("noah")
    assert slack_service.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is True
    assert clicks.finisher.update_message.call_args[0][1] == "999.002"


def test_an_accepted_click_takes_over_a_stale_record(clicks):
    """A record left by a run that already ended must not keep a new run untracked."""
    import json as _json

    key = "aurora:continue_notice:" + INCIDENT
    clicks.fake.store[key] = _json.dumps({"channel": "C1", "ts": "555.000", "requested_by": "x", "token": "old"})
    clicks.click("olivier")
    assert _json.loads(clicks.fake.store[key])["ts"] == "999.001"


def test_the_card_is_restored_even_if_the_notice_cannot_be_deleted(clicks):
    clicks.accept = [False]
    clicks.feedback.delete_message.side_effect = RuntimeError("slack down")
    clicks.click("olivier")
    assert clicks.feedback.update_message.call_args.kwargs["blocks"] == clicks.card
    assert clicks.fake.store == {}


def test_finishing_keeps_a_record_written_meanwhile(notice):
    """Only the record this call completed is deleted: a continuation started since keeps its own."""
    slack, client, fake = notice
    key = "aurora:continue_notice:" + INCIDENT

    def _new_continuation_starts(*_a, **_k):
        fake.store[key] = '{"channel": "C1", "ts": "222.333", "requested_by": "noah"}'

    client.update_message.side_effect = _new_continuation_starts
    assert slack.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is True
    assert "222.333" in fake.store[key]


def test_a_reservation_alone_is_not_a_notice_to_finish(notice):
    slack, client, fake = notice
    fake.store.clear()
    assert slack.reserve_continue_notice(INCIDENT, "tok") is True
    assert slack.reserve_continue_notice(INCIDENT, "other") is False  # held
    assert slack.finish_continue_notice(OWNER, {"incident_id": INCIDENT}) is False
    client.update_message.assert_not_called()
    slack.forget_continue_notice(INCIDENT, "other")  # not its reservation
    assert fake.store
    slack.forget_continue_notice(INCIDENT, "tok")
    assert fake.store == {}


def test_redis_scripting_is_used_for_compare_and_delete():
    client = MagicMock()
    client.eval.return_value = 1
    assert slack_service._delete_if_unchanged(client, "k", "v") is True
    script, numkeys, key, value = client.eval.call_args[0]
    assert numkeys == 1 and (key, value) == ("k", "v") and "redis.call('del'" in script
