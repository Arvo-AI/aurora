"""The sweep's statements against a real Postgres (skipped where there is none):
which incident a dead session takes with it, which reports count as lost, and
what reopening a chat writes."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

import chat.background.task as task


@pytest.fixture
def cur(db_session):
    """Temporary tables that shadow the real ones; nothing is kept."""
    with db_session.cursor() as cursor:
        cursor.execute("""
            CREATE TEMP TABLE chat_sessions (
                id varchar(50), user_id text, status text, heartbeat_at timestamp, updated_at timestamp,
                ui_state jsonb);
            CREATE TEMP TABLE incidents (
                id uuid, user_id text, aurora_chat_session_id uuid, aurora_status text, status text,
                rca_celery_task_id text, rca_run_task_id text, updated_at timestamp,
                aurora_summary text, aurora_summary_at timestamp, analyzed_at timestamp);
            CREATE TEMP TABLE incident_lifecycle_events (incident_id uuid, event_type text);
        """)
        yield cursor


def _now(cur):
    return task._db_now(cur)


def _session(cur, status="in_progress", beat_ago=None, updated_ago=60, user="u1"):
    sid = str(uuid.uuid4())
    cur.execute(
        "INSERT INTO chat_sessions VALUES (%s, %s, %s, "
        "LOCALTIMESTAMP - make_interval(mins => %s), LOCALTIMESTAMP - make_interval(mins => %s))",
        (sid, user, status, beat_ago, updated_ago),
    )
    return sid


def _incident(cur, aurora_status, session=None, status="analyzed", updated_ago=60, user="u1", events=()):
    iid = str(uuid.uuid4())
    cur.execute(
        "INSERT INTO incidents VALUES (%s, %s, %s, %s, %s, 'task-1', 'run-1', "
        "LOCALTIMESTAMP - make_interval(mins => %s), 'the report so far', LOCALTIMESTAMP - interval '2 hours')",
        (iid, user, session, aurora_status, status, updated_ago),
    )
    for event in events:
        cur.execute("INSERT INTO incident_lifecycle_events VALUES (%s, %s)", (iid, event))
    return iid


def _stale(cur):
    now = _now(cur)
    cur.execute(task._STALE_SESSIONS_SQL, ("u1", now - timedelta(minutes=5), now - timedelta(minutes=20)))
    return {str(row[0]): (str(row[1]) if row[1] else None) for row in cur.fetchall()}


def test_a_dead_session_takes_its_investigation_with_it_only_while_it_is_running(cur):
    expected = {}
    for aurora_status, dies in [("running", True), (None, True), ("error", False), ("hook_blocked", False),
                                ("complete", False), ("summarizing", False),
                                # Nothing of these has started, so nothing of them died.
                                ("queued", False), ("idle", False)]:
        sid = _session(cur, beat_ago=10)
        incident = _incident(cur, aurora_status, session=sid)
        expected[sid] = incident if dies else None
    expected[_session(cur, beat_ago=10)] = None  # a chat with no incident

    assert _stale(cur) == expected


def test_only_sessions_whose_worker_is_gone_are_found(cur):
    dead = _session(cur, beat_ago=6)
    never_started = _session(cur, beat_ago=None, updated_ago=21)
    _session(cur, beat_ago=1)                        # beating
    _session(cur, beat_ago=None, updated_ago=10)     # reopened and still queued
    _session(cur, beat_ago=10, updated_ago=1)        # reopened: the old beat does not count
    _session(cur, status="completed", beat_ago=10)
    _session(cur, beat_ago=10, user="u2")

    assert set(_stale(cur)) == {dead, never_started}


def _end_stalled(cur):
    threshold = _now(cur) - timedelta(minutes=task._STALLED_REPORT_MINUTES)
    cur.execute(task._END_STALLED_REPORTS_SQL, (task._STALLED_REPORT_TEXT, "u1", threshold))
    return {str(r[0]): r[1] for r in cur.fetchall()}


def _state(cur, incident):
    cur.execute("SELECT aurora_status, status, aurora_summary, analyzed_at IS NOT NULL, "
                "aurora_summary_at < LOCALTIMESTAMP - interval '1 hour', updated_at > LOCALTIMESTAMP - interval '1 minute' "
                "FROM incidents WHERE id = %s", (incident,))
    return cur.fetchone()


def test_a_report_nobody_has_written_for_half_an_hour_is_ended(cur):
    had_one = _incident(cur, "summarizing", updated_ago=31, events=("rca_started", "rca_completed"))
    first = _incident(cur, "summarizing", status="investigating", updated_ago=31, events=("rca_started",))
    untouched = [
        _incident(cur, "summarizing", updated_ago=29),                    # still being written
        _incident(cur, "summarizing", updated_ago=31, status="merged"),
        _incident(cur, "complete", updated_ago=31),
        _incident(cur, "summarizing", updated_ago=31, user="u2"),
    ]
    before = [_state(cur, incident) for incident in untouched]

    assert _end_stalled(cur) == {had_one: True, first: False}

    # Its earlier report stands, and the incident can be posted and asked about again.
    assert _state(cur, had_one) == ("complete", "analyzed", "the report so far", True, True, True)
    # Never reported: a failed summary, as when the summary itself fails.
    assert _state(cur, first) == ("error", "analyzed", task._STALLED_REPORT_TEXT, True, True, True)
    assert [_state(cur, incident) for incident in untouched] == before
    assert _end_stalled(cur) == {}  # ended once


def test_a_report_that_arrives_after_all_is_still_saved(cur):
    """The save keeps out a report older than the one stored, by the summary's
    time: ending a stalled report leaves that time alone."""
    incident = _incident(cur, "summarizing", updated_ago=31)
    cur.execute("SELECT LOCALTIMESTAMP - interval '40 minutes'")
    read_at = cur.fetchone()[0]  # the late report read the incident before the sweep ran
    _end_stalled(cur)

    cur.execute("UPDATE incidents SET aurora_summary = 'late' WHERE id = %s AND aurora_summary_at <= %s",
                (incident, read_at))
    assert cur.rowcount == 1


@pytest.mark.parametrize("status, reopened", [("completed", True), ("failed", True), ("cancelled", False)])
def test_reopening_a_chat_gives_it_a_run_to_watch(cur, db_session, monkeypatch, status, reopened):
    sid = _session(cur, status=status, beat_ago=90, updated_ago=90)
    other = _session(cur, status="completed", beat_ago=90, updated_ago=90)
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = db_session
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")

    cur.execute("UPDATE chat_sessions SET ui_state = %s WHERE id = %s",
                ('{"triggerMetadata": {"source": "slack", "thinking_message_ts": "1.1", "channel": "C1"}}', sid))
    db_session.commit()

    task.reopen_session(sid, "u1", {"source": "slack", "thinking_message_ts": "2.2", "turn": "t2"})
    db_session.rollback()  # what it wrote is kept, not left to whoever uses the connection next

    # Where this run's answer goes is written with the reopening, or not at all.
    cur.execute("SELECT ui_state->'triggerMetadata' FROM chat_sessions WHERE id = %s", (sid,))
    assert cur.fetchone()[0] == (
        {"source": "slack", "thinking_message_ts": "2.2", "channel": "C1", "turn": "t2"} if reopened
        else {"source": "slack", "thinking_message_ts": "1.1", "channel": "C1"})

    cur.execute("SELECT id, status, heartbeat_at IS NULL, updated_at > LOCALTIMESTAMP - interval '1 minute' "
                "FROM chat_sessions WHERE id IN (%s, %s)", (sid, other))
    rows = {r[0]: r[1:] for r in cur.fetchall()}
    assert rows[sid] == (("in_progress", True, True) if reopened else ("cancelled", False, False))
    assert rows[other] == ("completed", False, False)
    # Not yet picked up, so not yet lost: the sweep gives a queued run its 20 minutes.
    assert sid not in _stale(cur)


def test_a_chat_that_cannot_be_reopened_says_so(monkeypatch):
    """The question is then not started, and keeps its place: started on a chat still
    marked failed, it would take itself for one the sweep has answered for."""
    pool = MagicMock()
    pool.get_admin_connection.side_effect = ConnectionError("db down")
    monkeypatch.setattr(task, "db_pool", pool)
    with pytest.raises(ConnectionError):
        task.reopen_session("s1", "u1")


def test_a_chat_of_nobodys_org_is_not_reopened(monkeypatch):
    conn = MagicMock()
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: None)

    with pytest.raises(RuntimeError):
        task.reopen_session("s1", "u1")

    conn.cursor.return_value.__enter__.return_value.execute.assert_not_called()
    conn.commit.assert_not_called()


@pytest.mark.parametrize("metadata", [None, {"source": "grafana", "payload": "x"}])
def test_reopening_without_a_chat_reply_target_leaves_the_stored_one(cur, db_session, monkeypatch, metadata):
    sid = _session(cur, status="completed", beat_ago=90, updated_ago=90)
    cur.execute("UPDATE chat_sessions SET ui_state = %s WHERE id = %s", ('{"isBackground": true}', sid))
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = db_session
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")

    task.reopen_session(sid, "u1", metadata)

    cur.execute("SELECT status, ui_state FROM chat_sessions WHERE id = %s", (sid,))
    assert cur.fetchone() == ("in_progress", {"isBackground": True})


@pytest.mark.parametrize("status, reopened_for, over", [
    ("in_progress", "t1", False),   # picked up in time: the beat lands and the sweep leaves it
    ("failed", "t1", True),         # the sweep took it first
    ("cancelled", "t1", False),     # no beat lands, but nobody answered for it
    # Started by the version before, which did not reopen the chat: failed is how its last run left it.
    ("failed", "t0", False),
    ("failed", None, False),
])
def test_a_queued_question_starts_unless_the_sweep_took_its_chat(cur, db_session, monkeypatch, status, reopened_for, over):
    import utils.auth.stateless_auth as auth
    import utils.db.connection_pool as pool_module
    from utils.notifications import text_turns

    sid = _session(cur, status=status, beat_ago=None, updated_ago=21)
    if reopened_for:
        cur.execute("UPDATE chat_sessions SET ui_state = %s::jsonb WHERE id = %s",
                    (json.dumps({"triggerMetadata": {"source": "text", "turn": reopened_for}}), sid))
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = db_session
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(pool_module, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(auth, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(text_turns, "is_current", lambda session, turn: True)  # the sweep has not got to the turn yet

    assert task._turn_is_over(sid, "u1", "t1") is over
    cur.execute("SELECT heartbeat_at IS NOT NULL FROM chat_sessions WHERE id = %s", (sid,))
    assert cur.fetchone()[0] is (status == "in_progress")


def test_a_turn_given_away_while_the_first_beat_landed_is_over(monkeypatch):
    """The run stalled after its first look; the sweep handed the chat on and the
    next question reopened it, so the beat landed on that question's chat."""
    import chat.background.liveness as liveness
    from utils.notifications import text_turns

    looks = [True, False]
    monkeypatch.setattr(text_turns, "is_current", lambda session, turn: looks.pop(0))
    monkeypatch.setattr(liveness, "touch_session", lambda session, user: True)

    assert task._turn_is_over("s1", "u1", "t1") is True
    assert looks == []


def test_a_turn_given_away_is_over_and_a_run_that_is_no_turn_never_is(monkeypatch):
    from utils.notifications import text_turns

    monkeypatch.setattr(text_turns, "is_current", lambda session, turn: False)
    assert task._turn_is_over("s1", "u1", "t1") is True
    assert task._turn_is_over("s1", "u1", None) is False


def test_a_turn_that_cannot_be_checked_does_not_stop_the_question(monkeypatch):
    import chat.background.liveness as liveness
    from utils.notifications import text_turns

    def _down(*a):
        raise ConnectionError("db down")

    monkeypatch.setattr(text_turns, "is_current", lambda session, turn: True)
    monkeypatch.setattr(liveness, "touch_session", _down)
    assert task._turn_is_over("s1", "u1", "t1") is False


def test_a_turn_whose_owner_has_no_org_to_read_does_not_stop_the_question(monkeypatch):
    import chat.background.liveness as liveness
    from utils.notifications import text_turns

    monkeypatch.setattr(text_turns, "is_current", lambda session, turn: True)
    monkeypatch.setattr(liveness, "touch_session", lambda session, user: False)
    monkeypatch.setattr(task, "db_pool", MagicMock())
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: None)
    assert task._turn_is_over("s1", "u1", "t1") is False


def test_chats_with_questions_waiting_and_no_run_are_found(cur):
    stuck = _session(cur, status="completed", updated_ago=6)
    failed = _session(cur, status="failed", updated_ago=6)
    waiting = [
        stuck, failed,
        _session(cur, status="completed", updated_ago=2),     # its worker may still be handing on
        _session(cur, status="in_progress", updated_ago=6),   # being answered
        _session(cur, status="cancelled", updated_ago=6),
        _session(cur, status="completed", updated_ago=6, user="u2"),
    ]
    _session(cur, status="completed", updated_ago=6)          # no questions waiting

    cur.execute(task._FINISHED_CHATS_SQL, ("u1", waiting, _now(cur) - timedelta(minutes=5)))
    assert {r[0] for r in cur.fetchall()} == {stuck, failed}
