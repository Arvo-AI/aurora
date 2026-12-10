"""A monitor that was never started leaves no run row, so its verdict and schedule stand."""
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from services.actions import executor


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


def _action_row(monitor):
    return ("a1", "org-1", "Watch disk", "Check disk", "ask", {"monitor": True} if monitor else {})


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
    cur.execute.side_effect = lambda sql, *a: calls["delete"].append(sql) if sql.startswith("DELETE") else None
    task = ModuleType("chat.background.task")
    task.is_background_chat_allowed = lambda user_id: rig.allowed
    task.create_background_chat_session = MagicMock(side_effect=RuntimeError("no session"))
    task.run_background_chat = MagicMock()
    monkeypatch.setitem(sys.modules, "chat.background.task", task)
    rig.allowed = True
    rig.cur, rig.calls = cur, calls
    return rig


def _load(rig, monitor):
    rig.cur.fetchone.return_value = _action_row(monitor)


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
