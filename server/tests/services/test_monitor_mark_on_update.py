"""An update keeps the monitor mark the saved Action has: it neither drops it nor adds it."""
import json
from unittest.mock import MagicMock

import pytest
from flask import Flask

from routes.actions import actions_routes

ACTION_ID = "11111111-1111-4111-8111-111111111111"
MONITOR = {"interval_seconds": 600, "monitor": True}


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
    monkeypatch.setattr(actions_routes, "_get_action_response", lambda action_id: "the action")
    return cur


def _call(body):
    handler = actions_routes.update_action
    while hasattr(handler, "__wrapped__"):  # strip the RBAC wrapper (covered by tests/auth)
        handler = handler.__wrapped__
    with Flask(__name__).test_request_context("/x", method="PUT", json=body):
        return handler("user-1", ACTION_ID)


def _statements(cur):
    return [call.args[0] for call in cur.execute.call_args_list]


def _saved_config(cur, saved, body):
    """The trigger_config the update wrote, for an Action saved with `saved`."""
    cur.fetchone.side_effect = [(saved,), (ACTION_ID,)]
    assert _call(body) == "the action"
    for call in cur.execute.call_args_list:
        sql = call.args[0]
        if sql.startswith("UPDATE actions SET ") and "trigger_config = %s" in sql:
            columns = [part.split(" = ")[0] for part in sql[len("UPDATE actions SET "):].split(" WHERE ")[0].split(", ")]
            return json.loads(call.args[1][columns.index("trigger_config")])
    raise AssertionError("the update wrote no trigger_config")


# --- a monitor stays a monitor ----------------------------------------------

@pytest.mark.parametrize("body", [
    {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": 900}},
    {"trigger_config": {"interval_seconds": 900}},
    {"trigger_config": {"interval_seconds": 900, "monitor": False}},
    {"name": "Renamed", "trigger_config": {"interval_seconds": 900, "monitor": True}},
])
def test_an_update_that_changes_the_schedule_keeps_the_mark(cur, body):
    assert _saved_config(cur, MONITOR, body) == {"interval_seconds": 900, "monitor": True}


def test_an_update_that_sends_no_config_at_all_keeps_the_mark(cur):
    assert _saved_config(cur, MONITOR, {"trigger_config": None}) == MONITOR


# --- nothing else becomes one -----------------------------------------------

@pytest.mark.parametrize("saved", [{"interval_seconds": 604800}, {}, None])
def test_an_update_cannot_mark_an_action_that_is_not_a_monitor(cur, saved):
    body = {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": 900, "monitor": True}}
    assert _saved_config(cur, saved, body) == {"interval_seconds": 900}


def test_the_mark_is_not_added_outside_a_schedule_either(cur):
    body = {"trigger_type": "manual", "trigger_config": {"monitor": True}}
    assert _saved_config(cur, {}, body) == {}


# --- around it --------------------------------------------------------------

def test_an_update_of_an_action_that_does_not_exist_is_not_found(cur):
    cur.fetchone.side_effect = [None]
    _, status = _call({"trigger_config": {"interval_seconds": 900}})
    assert status == 404
    assert not any(sql.startswith("UPDATE") for sql in _statements(cur))


def test_an_update_without_a_config_does_not_read_the_saved_one(cur):
    cur.fetchone.side_effect = [(ACTION_ID,)]
    assert _call({"name": "Renamed"}) == "the action"
    assert not any(sql.startswith("SELECT trigger_config") for sql in _statements(cur))


def test_a_config_that_is_not_an_object_is_still_refused(cur):
    cur.fetchone.side_effect = [(MONITOR,)]
    _, status = _call({"trigger_config": "every hour"})
    assert status == 400


# --- the maker's Slack option survives an edit that does not know it ---------

def test_an_edit_from_the_actions_page_keeps_the_makers_option(cur):
    saved = {**MONITOR, "notify_maker": "cause"}
    body = {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": 900}}
    assert _saved_config(cur, saved, body) == {"interval_seconds": 900, "monitor": True, "notify_maker": "cause"}


def test_the_monitor_row_turns_the_option_off(cur):
    saved = {**MONITOR, "notify_maker": "cause"}
    body = {"trigger_config": {"interval_seconds": 600, "monitor": True, "notify_maker": "off"}}
    assert _saved_config(cur, saved, body) == {"interval_seconds": 600, "monitor": True}


def test_an_action_that_is_not_a_monitor_gets_no_option(cur):
    body = {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": 900, "notify_maker": "cause"}}
    assert _saved_config(cur, {"interval_seconds": 600, "notify_maker": "cause"}, body) == {"interval_seconds": 900}


def test_the_row_sends_the_option_alone_and_keeps_the_saved_interval(cur):
    # The row may show an older interval than the one saved since: it must not write it back.
    body = {"trigger_config": {"notify_maker": "cause"}}
    assert _saved_config(cur, {"interval_seconds": 3600, "monitor": True}, body) == \
        {"interval_seconds": 3600, "monitor": True, "notify_maker": "cause"}


def test_every_update_drops_the_checks_of_a_monitor_it_leaves_off(cur):
    cur.fetchone.side_effect = [(ACTION_ID,)]
    assert _call({"enabled": False}) == "the action"
    assert any(sql.lstrip().startswith("DELETE FROM monitor_checks") for sql in _statements(cur))
