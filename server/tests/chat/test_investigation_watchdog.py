"""An investigation that stops making progress is stopped, not left to the time limit.

The heartbeat proves the worker process is alive, and keeps proving it while the
investigation waits on a call that will never return. The watchdog is what ends
that wait: it cancels a run with no progress past its deadline, and a call that
enforces its own limit (a command, a sub-agent) pushes the deadline out to that
limit, so a long query is waited for and a hang is not.
"""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from chat.background import liveness
from utils import progress_watch
from utils.progress_watch import ProgressTracker, bounded_call, note_progress

SESSION = "33333333-3333-3333-3333-333333333333"
USER = "user-1"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# --- the tracker ------------------------------------------------------------------

def test_quiet_past_the_idle_window_is_a_stall():
    clock = _Clock()
    tracker = ProgressTracker(600, clock=clock)
    clock.now += 599
    assert tracker.stall_reason() is None
    clock.now += 2
    assert tracker.stall_reason() == "no progress for 601s"


def test_progress_restarts_the_idle_window():
    clock = _Clock()
    tracker = ProgressTracker(600, clock=clock)
    clock.now += 500
    tracker.progress()
    clock.now += 500
    assert tracker.stall_reason() is None


def test_a_long_command_inside_its_own_timeout_is_not_a_stall():
    """A 20-minute query with a 20-minute timeout runs well past the idle window."""
    clock = _Clock()
    tracker = ProgressTracker(600, clock=clock)
    with tracker.bounded(1200, "command 'bq'"):
        clock.now += 1200 + progress_watch.BOUND_GRACE_SECONDS
        assert tracker.stall_reason() is None
        clock.now += 1
        assert tracker.stall_reason() == "command 'bq' ran 1321s, past its 1200s limit"


def test_the_end_of_a_bounded_call_counts_as_progress():
    clock = _Clock()
    tracker = ProgressTracker(600, clock=clock)
    with tracker.bounded(1200, "command 'bq'"):
        clock.now += 1000
    clock.now += 599
    assert tracker.stall_reason() is None


def test_parallel_sub_agents_are_waited_for_until_the_longest_limit():
    clock = _Clock()
    tracker = ProgressTracker(600, clock=clock)
    with tracker.bounded(300, "sub-agent a"), tracker.bounded(900, "sub-agent b"):
        clock.now += 900 + progress_watch.BOUND_GRACE_SECONDS
        assert tracker.stall_reason() is None
        clock.now += 1
        assert "sub-agent b" in tracker.stall_reason()


def test_a_zero_idle_window_turns_the_check_off():
    clock = _Clock()
    tracker = ProgressTracker(0, clock=clock)
    clock.now += 10_000
    assert tracker.stall_reason() is None


def test_reports_outside_a_watched_run_do_nothing():
    note_progress()
    with bounded_call(10, "command 'kubectl'"):
        pass


# --- the watchdog, end to end ------------------------------------------------------

@pytest.fixture
def beats(monkeypatch):
    seen = []
    monkeypatch.setattr(liveness, "touch_session", lambda s, u: seen.append(time.monotonic()) or True)
    return seen


def test_a_hung_call_is_cancelled_and_reported_as_a_stall(beats):
    async def _waits_forever():
        await asyncio.Event().wait()  # a reply that never comes

    started = time.monotonic()
    with pytest.raises(liveness.InvestigationStalled, match="no progress"):
        liveness.run_watched(_waits_forever(), SESSION, USER, interval=0.01, idle_seconds=0.1)
    assert time.monotonic() - started < 2


# The three runs below must NOT be stopped, so their idle window has to outlast a
# pause of the test process itself: a full garbage collection in this suite, or a
# busy CI machine, freezes every thread for 0.15 s and more. With a 0.1 s window
# that pause alone was read as a stall. Each run still lasts two idle windows, so
# it only finishes if its progress really reaches the watchdog.
LEFT_ALONE_IDLE_SECONDS = 0.5


def test_a_run_that_keeps_reporting_progress_is_left_alone(beats):
    async def _streams():
        for _ in range(20):
            note_progress()  # a model chunk
            await asyncio.sleep(0.05)
        return "answer"

    assert liveness.run_watched(
        _streams(), SESSION, USER, interval=0.01, idle_seconds=LEFT_ALONE_IDLE_SECONDS,
    ) == "answer"


def test_a_long_command_inside_its_limit_is_left_alone(beats):
    async def _long_command():
        with bounded_call(5.0, "command 'bq'"):
            await asyncio.sleep(1.0)  # two idle windows, inside its own limit
        return "rows"

    assert liveness.run_watched(
        _long_command(), SESSION, USER, interval=0.01, idle_seconds=LEFT_ALONE_IDLE_SECONDS,
    ) == "rows"


def test_a_command_past_its_own_limit_is_a_stall(beats, monkeypatch):
    monkeypatch.setattr(progress_watch, "BOUND_GRACE_SECONDS", 0)

    async def _overruns():
        with bounded_call(0.1, "command 'kubectl'"):
            await asyncio.Event().wait()

    with pytest.raises(liveness.InvestigationStalled, match="command 'kubectl'"):
        liveness.run_watched(_overruns(), SESSION, USER, interval=0.01, idle_seconds=0.05)


def test_progress_from_a_tool_thread_reaches_the_watchdog(beats):
    """Sync tools run on executor threads that copy the context, as LangChain does."""
    def _tool():
        for _ in range(20):
            note_progress()
            time.sleep(0.05)
        return "done"

    async def _runs_tool():
        return await asyncio.to_thread(_tool)

    assert liveness.run_watched(
        _runs_tool(), SESSION, USER, interval=0.01, idle_seconds=LEFT_ALONE_IDLE_SECONDS,
    ) == "done"


def test_a_blocked_loop_stops_the_beats_and_asks_for_an_interrupt(beats, monkeypatch):
    """The cancel cannot land while a synchronous call blocks the loop. The
    watchdog then stops vouching for the worker, so the sweep fails it, and
    asks Celery's soft-limit handler to break the call."""
    monkeypatch.setattr(liveness, "CANCEL_GRACE_SECONDS", 0.1)
    interrupts = []
    monkeypatch.setattr(liveness, "_interrupt_main_thread", lambda: interrupts.append(time.monotonic()) or True)

    async def _blocks_then_awaits():
        time.sleep(0.6)  # a synchronous call with no timeout
        await asyncio.sleep(0)

    with pytest.raises(liveness.InvestigationStalled):
        liveness.run_watched(_blocks_then_awaits(), SESSION, USER, interval=0.01, idle_seconds=0.1)

    assert interrupts, "the watchdog never escalated"
    beats_after_giving_up = [b for b in beats if b > interrupts[0]]
    assert beats_after_giving_up == []


def test_the_soft_limit_raised_by_the_watchdog_is_reported_as_a_stall(beats, monkeypatch):
    monkeypatch.setattr(liveness, "CANCEL_GRACE_SECONDS", 0.05)

    class _SoftTimeLimitExceeded(Exception):
        pass

    def _interrupt():
        raise_in_main.set()
        return True

    raise_in_main = threading.Event()
    monkeypatch.setattr(liveness, "_interrupt_main_thread", _interrupt)

    async def _blocked():
        # Stands in for the blocked call the signal handler breaks out of.
        while not raise_in_main.wait(0.01):
            pass
        raise _SoftTimeLimitExceeded()

    with pytest.raises(liveness.InvestigationStalled) as info:
        liveness.run_watched(_blocked(), SESSION, USER, interval=0.01, idle_seconds=0.05)
    assert isinstance(info.value.__cause__, _SoftTimeLimitExceeded)


def test_an_ordinary_error_is_not_dressed_up_as_a_stall(beats):
    async def _fails():
        raise ValueError("provider rejected the request")

    with pytest.raises(ValueError):
        liveness.run_watched(_fails(), SESSION, USER, interval=0.01, idle_seconds=60)


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="POSIX only")
def test_no_interrupt_without_a_soft_limit_handler(monkeypatch):
    """SIGUSR1's default action kills the process."""
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_DFL)
    kills = []
    monkeypatch.setattr(liveness.os, "kill", lambda *a: kills.append(a))
    assert liveness._interrupt_main_thread() is False
    assert kills == []


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="POSIX only")
def test_interrupt_uses_the_installed_soft_limit_handler(monkeypatch):
    monkeypatch.setattr(signal, "getsignal", lambda _sig: lambda *_a: None)
    kills = []
    monkeypatch.setattr(liveness.os, "kill", lambda *a: kills.append(a))
    assert liveness._interrupt_main_thread() is True
    assert kills == [(liveness.os.getpid(), signal.SIGUSR1)]


# --- the timings line up -------------------------------------------------------------

@pytest.fixture
def task():
    import chat.background.task as task_mod
    return task_mod


def test_beats_are_far_more_frequent_than_the_sweep_windows(task):
    """The original bug: a refresh every 5 minutes against a 3-minute window."""
    assert liveness.HEARTBEAT_INTERVAL_SECONDS * 5 <= 3 * 60  # dead-task window
    assert liveness.HEARTBEAT_INTERVAL_SECONDS * 10 <= task._DEAD_WORKER_MINUTES * 60


def test_the_stall_window_outlasts_a_model_call_with_its_retries():
    from chat.investigation_timeout import DEFAULT_INVESTIGATION_STALL_SECONDS
    # The slowest provider setting: 120 s per attempt, 3 retries.
    assert DEFAULT_INVESTIGATION_STALL_SECONDS > 120 * 4


@pytest.mark.parametrize("raw, expected", [
    ("", 600), ("900", 900), ("0", 0), ("-5", 0), ("30", 120), ("soon", 600),
])
def test_stall_window_setting(monkeypatch, raw, expected):
    from chat.investigation_timeout import investigation_stall_seconds
    monkeypatch.setenv("INVESTIGATION_STALL_SECONDS", raw)
    assert investigation_stall_seconds() == expected


# --- the sweep -----------------------------------------------------------------------

DB_NOW = datetime(2026, 11, 11, 12, 0, 0)


class _ScriptedCursor:
    """Answers the sweep's queries from a script keyed on a fragment of the SQL."""

    def __init__(self, script):
        self.script = script
        self.executed = []
        self._last = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))
        self._last = " ".join(sql.split())

    def _answer(self):
        for fragment, rows in self.script.items():
            if fragment in self._last:
                return rows
        return []

    def fetchone(self):
        rows = self._answer()
        return rows[0] if rows else None

    def fetchall(self):
        return list(self._answer())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_sweep(monkeypatch, task, script, on_commit=None):
    cursor = _ScriptedCursor({"SELECT LOCALTIMESTAMP": [(DB_NOW,)], "FROM users": [("u1",)], **script})
    conn = MagicMock()
    if on_commit:  # told the statements run so far, at each commit
        conn.commit.side_effect = lambda: on_commit(cursor.executed)
    conn.cursor.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(task, "db_pool", pool)
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(task, "_propagate_suggestion_status", lambda *a, **k: None)
    monkeypatch.setattr(task, "_record_rca_error", lambda *a, **k: None)
    monkeypatch.setattr(task, "_notify_orphaned_chat_reply", lambda *a, **k: None)
    monkeypatch.setattr(task, "announced", [], raising=False)
    monkeypatch.setattr(task, "_announce_unwritten_report", lambda *told: task.announced.append(told))
    revoked = []
    monkeypatch.setattr(task.celery_app, "control", SimpleNamespace(
        revoke=lambda task_id, terminate=False: revoked.append((task_id, terminate)),
    ))
    import utils.notifications.dispatcher as dispatcher
    monkeypatch.setattr(dispatcher, "notify_investigation_failed", lambda *a, **k: None)
    cursor.swept = task._sweep_stale_background_chats()
    return cursor, revoked


def test_a_beaten_session_is_failed_after_five_quiet_minutes_and_a_queued_one_after_twenty(monkeypatch, task):
    cursor, _ = _run_sweep(monkeypatch, task, {})
    sql, params = next(e for e in cursor.executed if "cs.heartbeat_at IS NOT NULL" in e[0])
    assert "GREATEST(cs.heartbeat_at, cs.updated_at) < %s" in sql
    assert "cs.heartbeat_at IS NULL AND cs.updated_at < %s" in sql
    # Thresholds come from the database clock that wrote the beats.
    assert params == ("u1", DB_NOW - timedelta(minutes=5), DB_NOW - timedelta(minutes=20))


def test_the_dead_task_check_reads_the_heartbeat(monkeypatch, task):
    cursor, _ = _run_sweep(monkeypatch, task, {})
    sql, params = next(e for e in cursor.executed if "i.rca_celery_task_id IS NOT NULL" in e[0])
    assert "GREATEST(cs.heartbeat_at, COALESCE(cs.updated_at, i.updated_at)) as last_activity" in sql
    assert params == (DB_NOW - timedelta(minutes=3), "u1")


def test_a_dead_task_is_revoked_so_a_stuck_worker_frees_its_slot(monkeypatch, task):
    stale = DB_NOW - timedelta(minutes=6)
    monkeypatch.setattr(task.celery_app, "AsyncResult", lambda _t: SimpleNamespace(state="STARTED", result=None))
    _, revoked = _run_sweep(monkeypatch, task, {
        "i.rca_celery_task_id IS NOT NULL": [("inc-1", "task-1", SESSION, stale, True)],
        "FROM execution_steps": [],
        "FROM rca_findings": [],
        "UPDATE incidents SET aurora_status = 'error'": [("inc-1",)],
        "UPDATE chat_sessions": [(SESSION, {})],
    })
    assert revoked == [("task-1", True)]


def test_a_live_task_is_not_revoked(monkeypatch, task):
    fresh = DB_NOW - timedelta(seconds=20)
    monkeypatch.setattr(task.celery_app, "AsyncResult", lambda _t: SimpleNamespace(state="STARTED", result=None))
    _, revoked = _run_sweep(monkeypatch, task, {
        "i.rca_celery_task_id IS NOT NULL": [("inc-1", "task-1", SESSION, fresh, True)],
    })
    assert revoked == []


def test_the_stale_session_claim_rechecks_the_heartbeat(monkeypatch, task):
    """A beat landing between the sweep's SELECT and its UPDATE must keep the
    session alive, so the claim repeats the staleness test the SELECT used."""
    cursor, _ = _run_sweep(monkeypatch, task, {
        "cs.heartbeat_at IS NOT NULL": [(SESSION, None, None, False)],
    })
    sql, params = next(e for e in cursor.executed if e[0].startswith("UPDATE chat_sessions"))
    assert "GREATEST(heartbeat_at, updated_at) < %s" in sql
    assert "heartbeat_at IS NULL AND updated_at < %s" in sql
    assert params[1:] == (SESSION, DB_NOW - timedelta(minutes=5), DB_NOW - timedelta(minutes=20))


def test_a_task_that_beats_after_the_dead_check_is_left_alone(monkeypatch, task):
    """The session row is locked and its beat rechecked before the incident is
    failed or the task revoked."""
    stale = DB_NOW - timedelta(minutes=6)
    monkeypatch.setattr(task.celery_app, "AsyncResult", lambda _t: SimpleNamespace(state="STARTED", result=None))
    cursor, revoked = _run_sweep(monkeypatch, task, {
        "i.rca_celery_task_id IS NOT NULL": [("inc-1", "task-1", SESSION, stale, True)],
        "FROM execution_steps": [],
        "FROM rca_findings": [],
        "FOR UPDATE": [(True,)],  # the worker beat in the meantime
    })
    lock_sql, lock_params = next(e for e in cursor.executed if "FOR UPDATE" in e[0])
    assert lock_params == (DB_NOW - timedelta(minutes=3), SESSION)
    assert revoked == []
    assert not any(e[0].startswith("UPDATE incidents SET aurora_status = 'error'") for e in cursor.executed)


def test_a_report_nobody_is_writing_any_more_is_ended_by_the_sweep(monkeypatch, task):
    """A dead summary worker left the incident 'summarizing' for good: its RCA was
    then neither posted nor asked about. (The statement itself: test_stale_sweep_sql.py.)"""
    committed = []
    cursor, _ = _run_sweep(monkeypatch, task, {"s.aurora_status = 'summarizing'": [("inc-7", True), ("inc-8", False)]},
                           on_commit=lambda executed: committed.append(executed[-1][0]))

    sql, params = next(e for e in cursor.executed if "s.aurora_status = 'summarizing'" in e[0])
    assert params == (task._STALLED_REPORT_TEXT, "u1", DB_NOW - timedelta(minutes=30))
    assert cursor.swept["stalled_reports"] == 2
    assert sql in committed
    assert task.announced == [("u1", "inc-7", True), ("u1", "inc-8", False)]


def test_a_chat_whose_turn_was_never_handed_on_gets_its_next_question(monkeypatch, task):
    """The worker died after marking the chat finished: no sweep looked at it again."""
    from utils.notifications import text_turns

    handed_on = []
    monkeypatch.setattr(text_turns, "waiting_sessions", lambda: ["s-stuck", "s-busy"])
    monkeypatch.setattr(text_turns, "restart", lambda session, quiet: handed_on.append((session, quiet)))
    cursor, _ = _run_sweep(monkeypatch, task, {"id = ANY(%s)": [("s-stuck",)]})

    _, params = next(e for e in cursor.executed if "id = ANY(%s)" in e[0])
    assert params == ("u1", ["s-stuck", "s-busy"], DB_NOW - timedelta(minutes=5))
    # As long as a run that never started gets: a question still waiting for a
    # worker renews nothing, and its turn is not the dead worker's.
    assert handed_on == [("s-stuck", task._NEVER_STARTED_MINUTES * 60)]


@pytest.mark.parametrize("fails", [False, True])
def test_the_sweep_saves_alerts_left_queued_and_goes_on_if_it_cannot(monkeypatch, task, fails):
    from chat.background import context_updates
    from utils.notifications import text_turns

    calls = []

    def save():
        calls.append(1)
        if fails:
            raise ConnectionError("redis down")
        return 0

    monkeypatch.setattr(context_updates, "save_updates_left_queued", save)
    monkeypatch.setattr(text_turns, "waiting_sessions", lambda: [])
    cursor, _ = _run_sweep(monkeypatch, task, {})

    assert calls == [1]
    assert "error" not in cursor.swept
    assert any("chat_sessions" in e[0] for e in cursor.executed)  # the rest of the sweep ran


def test_a_chat_that_cannot_be_restarted_does_not_end_the_sweep(monkeypatch, task):
    from utils.notifications import text_turns

    tried = []

    def _restart(session, quiet):
        tried.append(session)
        raise ConnectionError("broker down")

    monkeypatch.setattr(text_turns, "waiting_sessions", lambda: ["s-1", "s-2"])
    monkeypatch.setattr(text_turns, "restart", _restart)
    cursor, _ = _run_sweep(monkeypatch, task, {"id = ANY(%s)": [("s-1",), ("s-2",)]})

    assert tried == ["s-1", "s-2"]
    assert "error" not in cursor.swept  # the rest of the sweep ran
    assert any("FROM action_runs" in sql or "rca_findings" in sql for sql, _ in cursor.executed)


def test_no_chat_is_looked_up_when_no_question_waits(monkeypatch, task):
    from utils.notifications import text_turns

    monkeypatch.setattr(text_turns, "waiting_sessions", lambda: [])
    cursor, _ = _run_sweep(monkeypatch, task, {})
    assert not any("id = ANY(%s)" in sql for sql, _ in cursor.executed)


def test_a_question_whose_worker_died_does_not_fail_the_finished_investigation(monkeypatch, task):
    """The sweep's own row: the session is failed and answered for, the incident is not touched."""
    cursor, revoked = _run_sweep(monkeypatch, task, {
        "cs.heartbeat_at IS NOT NULL": [(SESSION, None, None, None)],  # no incident joined: it is complete
        "UPDATE chat_sessions": [(SESSION, {"triggerMetadata": {"source": "slack"}})],
    })
    select = next(sql for sql, _ in cursor.executed if "cs.heartbeat_at IS NOT NULL" in sql)
    # Which incidents the statement leaves out: test_stale_sweep_sql.py, on a real database.
    assert select == " ".join(task._STALE_SESSIONS_SQL.split())
    assert not any(sql.startswith("UPDATE incidents SET aurora_status = 'error'") for sql, _ in cursor.executed)
    assert revoked == []


@pytest.mark.parametrize("notifier_down", [False, True])
def test_whoever_waits_for_an_unwritten_report_is_told(monkeypatch, task, notifier_down):
    import utils.notifications.dispatcher as dispatcher
    import utils.notifications.slack_notification_service as slack_service

    told = []

    def _notify(user_id, incident_id, error_message=None):
        told.append(("failed", user_id, incident_id, error_message))
        if notifier_down:
            raise ConnectionError("down")

    def _close(user_id, incident, failed=False, blocked=False):
        told.append(("notice closed", user_id, incident, failed))
        if notifier_down:
            raise ConnectionError("down")

    monkeypatch.setattr(dispatcher, "notify_investigation_failed", _notify)
    monkeypatch.setattr(slack_service, "finish_continue_notice", _close)

    # Never reported: the failure. A notifier that is down does not stop the sweep.
    task._announce_unwritten_report("u1", "inc-8", False)
    # An earlier report is kept: only a continuation's "Continuing…" notice is closed
    # (there is none after a follow-up's rewrite, and then this does nothing).
    task._announce_unwritten_report("u1", "inc-7", True)

    assert told == [("failed", "u1", "inc-8", task._STALLED_REPORT_TEXT),
                    ("notice closed", "u1", {"incident_id": "inc-7"}, True)]
