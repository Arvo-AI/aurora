"""A monitor that was never started leaves no run row, so its verdict and schedule stand."""
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from services.actions import executor


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


def _action_row(monitor, mode="ask", enabled=True):
    return ("a1", "org-1", "Watch disk", "Check disk", mode, {"monitor": True} if monitor else {}, enabled)


@pytest.fixture
def rig(monkeypatch):
    calls = {"create": [], "update": [], "delete": []}
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(executor, "db_pool", pool)
    monkeypatch.setattr(executor, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(executor, "_create_run", lambda *a, **k: calls["create"].append(k.get("status")) or "run-1")
    monkeypatch.setattr(executor, "_update_run", lambda *a, **k: calls["update"].append(k))
    # Every monitor reads its study before it runs; these monitors have one.
    monkeypatch.setattr(executor, "saved_study", lambda *a, **k: "CHECK: df -h")
    monkeypatch.setattr(executor, "for_run", lambda user_id, action, study: (None, study))  # made by a person
    cur.execute.side_effect = lambda sql, *a: calls["delete"].append(sql) if sql.startswith("DELETE") else None
    task = ModuleType("chat.background.task")
    task.is_background_chat_allowed = lambda user_id: rig.allowed
    task.create_background_chat_session = MagicMock(side_effect=RuntimeError("no session"))
    task.run_background_chat = MagicMock()
    monkeypatch.setitem(sys.modules, "chat.background.task", task)
    rig.allowed = True
    rig.cur, rig.calls = cur, calls
    return rig


def _load(rig, monitor, mode="ask"):
    rig.cur.fetchone.return_value = _action_row(monitor, mode)


def _session_is_made(broker_down=False):
    task = sys.modules["chat.background.task"]
    task.create_background_chat_session = MagicMock(return_value="s1")
    if broker_down:
        task.run_background_chat.delay.side_effect = RuntimeError("broker down")
    return task


def test_rate_limited_monitor_records_no_run(rig):
    _load(rig, True)
    rig.allowed = False
    with pytest.raises(ValueError, match="Rate limited"):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["create"] == []


def test_rate_limited_ordinary_action_still_records_an_error_run(rig):
    _load(rig, False)
    rig.allowed = False
    with pytest.raises(ValueError, match="Rate limited"):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["create"] == ["error"]


def test_monitor_that_fails_to_start_drops_its_run(rig):
    _load(rig, True)
    with pytest.raises(RuntimeError):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["create"] == ["pending"]
    assert rig.calls["update"] == []
    assert any(sql.startswith("DELETE FROM action_runs") for sql in rig.calls["delete"])


def test_ordinary_action_that_fails_to_start_is_marked_error(rig):
    _load(rig, False)
    with pytest.raises(RuntimeError):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["update"] == [{"status": "error", "error": "Failed to create chat session"}]


@pytest.mark.parametrize("version", ["legacy", "off"])
def test_a_monitor_does_not_run_on_another_monitoring_version(rig, monkeypatch, version):
    monkeypatch.setenv("MONITORING_VERSION", version)
    _load(rig, True)
    with pytest.raises(ValueError, match="not found"):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["create"] == []


@pytest.mark.parametrize("version", ["legacy", "off"])
def test_an_ordinary_action_runs_on_every_monitoring_version(rig, monkeypatch, version):
    monkeypatch.setenv("MONITORING_VERSION", version)
    _load(rig, False)
    with pytest.raises(RuntimeError):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["create"] == ["pending"]


def test_monitor_that_fails_to_enqueue_drops_its_run_and_its_chat_session(rig):
    _load(rig, True)
    _session_is_made(broker_down=True)
    with pytest.raises(RuntimeError):
        executor.dispatch_action("a1", "u1")
    assert [sql.split(" WHERE")[0] for sql in rig.calls["delete"]] == [
        "DELETE FROM action_runs", "DELETE FROM chat_sessions",
    ]


def test_ordinary_action_that_fails_to_enqueue_keeps_the_session_its_error_run_points_at(rig):
    _load(rig, False)
    _session_is_made(broker_down=True)
    with pytest.raises(RuntimeError):
        executor.dispatch_action("a1", "u1")
    assert rig.calls["delete"] == []
    assert rig.calls["update"] == [
        {"chat_session_id": "s1"}, {"status": "error", "error": "Failed to enqueue: broker down"},
    ]


@pytest.mark.parametrize("monitor, stored, runs_in", [
    # A monitor only reads, whatever mode its row holds.
    (True, "agent", "ask"), (True, "ask", "ask"),
    (False, "agent", "agent"), (False, "ask", "ask"),
])
def test_a_monitor_always_runs_in_ask_mode(rig, monitor, stored, runs_in):
    _load(rig, monitor, stored)
    task = _session_is_made()
    executor.dispatch_action("a1", "u1")
    assert task.run_background_chat.delay.call_args.kwargs["mode"] == runs_in


@pytest.mark.parametrize("context, trigger", [
    ({"source": "schedule"}, "schedule"),
    ({"source": "on_incident", "incident_id": None}, "on_incident"),
    ({}, None),                                 # a person pressed Run
])
def test_the_session_says_what_started_the_action(rig, context, trigger):
    _load(rig, False)
    task = _session_is_made()
    executor.dispatch_action("a1", "u1", context)
    meta = task.create_background_chat_session.call_args.kwargs["trigger_metadata"]
    assert meta.get("trigger") == trigger


@pytest.mark.parametrize("context, marked", [
    ({"source": "second_look"}, True),
    ({"source": "checks", "off": ["web"]}, False),
    ({"source": "schedule"}, False),
])
def test_only_the_run_a_fixer_asked_for_is_marked_for_the_main_model(rig, monkeypatch, context, marked):
    _load(rig, True)
    task = _session_is_made()
    monkeypatch.setattr(executor, "raised_incidents", lambda user_id, action_id: [])
    executor.dispatch_action("a1", "u1", context)
    meta = task.run_background_chat.delay.call_args.kwargs["trigger_metadata"]
    assert (meta.get("monitor_second_look") is True) is marked


@pytest.mark.parametrize("source", ["checks", "second_look"])
def test_a_paused_monitor_is_not_run_for_its_checks(rig, source):
    rig.cur.fetchone.return_value = _action_row(True, enabled=False)
    with pytest.raises(ValueError, match="paused"):
        executor.dispatch_action("a1", "u1", {"source": source})
    assert rig.calls["create"] == []


def test_a_person_can_still_run_a_paused_monitor(rig):
    rig.cur.fetchone.return_value = _action_row(True, enabled=False)
    _session_is_made()
    assert executor.dispatch_action("a1", "u1", {"source": "manual"}) == "run-1"


@pytest.mark.parametrize("written, told", [(("a1",), [("u1", "a1", "run-1")]), (None, [])])
def test_an_error_is_recorded_once_and_never_over_a_run_that_ended_well(rig, monkeypatch, written, told):
    from services.actions import monitor_wake

    seen = []
    pool = executor.db_pool
    pool.get_admin_connection.return_value = pool.get_connection.return_value
    rig.cur.execute.side_effect = None
    rig.cur.fetchone.return_value = written
    monkeypatch.setattr(monitor_wake, "after_run", lambda user, action, run, failed: seen.append((user, action, run)))
    assert executor.update_action_run_status("run-1", "error", "u1", "boom") is (written is not None)
    sql, params = rig.cur.execute.call_args[0]
    assert "NOT (%s = 'error' AND status IN ('success', 'error'))" in sql
    assert params[-2:] == ("run-1", "error")
    assert seen == told
