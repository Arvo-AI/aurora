"""A monitor only reads: it is saved in ask mode, and it is not told how to make changes."""
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from flask import Flask

from routes.actions import actions_routes
from services.actions import executor

MONITOR = {"interval_seconds": 600, "monitor": True}
SCHEDULED = {"interval_seconds": 600}


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


@pytest.fixture
def cur(monkeypatch):
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(actions_routes, "db_pool", pool)
    return cur


def _call(name, body, *args):
    handler = getattr(actions_routes, name)
    while hasattr(handler, "__wrapped__"):  # strip the RBAC wrapper (covered by tests/auth)
        handler = handler.__wrapped__
    with Flask(__name__).test_request_context("/x", method="POST", json=body):
        return handler("user-1", *args)


def _create(cur, mode, trigger_config):
    cur.fetchone.side_effect = [("org-1",), ("a1", datetime(2026, 1, 1))]
    response, status = _call("create_action", {
        "name": "Watch disk", "instructions": "Check disk", "trigger_type": "on_schedule",
        "trigger_config": trigger_config, "mode": mode,
    })
    assert status == 201
    inserted_mode = cur.execute.call_args.args[1][-1]
    return response.get_json()["mode"], inserted_mode


# --- saved in ask mode ------------------------------------------------------

@pytest.mark.parametrize("sent", ["agent", "ask"])
def test_a_monitor_is_created_in_ask_mode_whatever_mode_is_sent(cur, sent):
    assert _create(cur, sent, MONITOR) == ("ask", "ask")


def test_an_ordinary_scheduled_action_is_created_in_the_mode_sent(cur):
    assert _create(cur, "agent", SCHEDULED) == ("agent", "agent")


@pytest.mark.parametrize("version", ["legacy", "off"])
def test_where_monitors_are_not_actions_the_mark_is_not_saved_and_neither_is_the_mode_forced(cur, monkeypatch, version):
    monkeypatch.setenv("MONITORING_VERSION", version)
    assert _create(cur, "agent", MONITOR) == ("agent", "agent")


@pytest.mark.parametrize("body", [
    {"mode": "agent"},
    {"trigger_type": "on_schedule", "trigger_config": MONITOR, "mode": "agent"},
    {"name": "Renamed"},
])
def test_every_update_ends_by_putting_a_monitor_back_in_ask_mode(cur, monkeypatch, body):
    monkeypatch.setattr(actions_routes, "_get_action_response", lambda action_id: "the action")
    action_id = "11111111-1111-4111-8111-111111111111"
    cur.fetchone.return_value = (action_id,)
    assert _call("update_action", body, action_id) == "the action"
    sql, params = cur.execute.call_args.args
    assert sql == ("UPDATE actions SET mode = %s "
                   "WHERE id = %s AND trigger_config->>'monitor' = 'true' AND mode <> %s")
    assert params == ("ask", action_id, "ask")


# --- not told how to make changes -------------------------------------------

def _prompt(trigger_config):
    action = {"name": "Watch disk", "instructions": "Check disk", "trigger_config": trigger_config}
    return executor.build_action_prompt(action, {})[0]


def test_a_monitor_gets_its_own_guidelines_and_not_the_ones_for_making_changes():
    prompt = _prompt(MONITOR)
    assert "## Guidelines" not in prompt
    assert "open a PR" not in prompt and "anchored edit" not in prompt
    # Its own section comes last, after the document it keeps.
    assert prompt.index("## Maintain a Living Document") < prompt.index("## Monitor")
    monitor_section = prompt.split("## Monitor\n")[1]
    assert "Change nothing; the document above is the only thing you write." in monitor_section
    assert "VERDICT: OK" in monitor_section


def test_an_ordinary_action_keeps_the_guidelines_for_making_changes():
    prompt = _prompt(SCHEDULED)
    assert "## Guidelines" in prompt and "open a PR" in prompt and "anchored edit" in prompt
    assert "## Monitor" not in prompt
