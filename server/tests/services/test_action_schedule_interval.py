"""A scheduled Action's interval has one rule: the API and the scheduler apply the same one.

The scheduler reads the saved value as text and applies the rule to each
Action, so a saved value outside the rule counts as not scheduled.
"""

import importlib.util
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from routes.actions import actions_routes
from services.actions import executor, scheduler
from services.actions.schedule import (
    INTERVAL_ERROR, MAX_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS, stored_interval, usable_interval,
)

TOO_BIG_FOR_AN_INTEGER_COLUMN = 2_592_000_000  # 30000 days


@pytest.mark.parametrize("value,expected", [
    (MIN_INTERVAL_SECONDS, 300),
    (3600, 3600),
    (300.7, 300),
    (MAX_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS),
])
def test_an_interval_inside_the_range_is_kept_as_whole_seconds(value, expected):
    assert usable_interval(value) == expected


@pytest.mark.parametrize("value", [
    299, 299.9, 0, -3600, MAX_INTERVAL_SECONDS + 1, TOO_BIG_FOR_AN_INTEGER_COLUMN, 2 ** 63,
    float("inf"), float("nan"), True, None, "3600", [3600], {"seconds": 3600},
])
def test_anything_else_is_not_an_interval(value):
    assert usable_interval(value) is None


@pytest.mark.parametrize("text,expected", [
    ("300", 300),
    ("86400", 86400),
    (str(MAX_INTERVAL_SECONDS), MAX_INTERVAL_SECONDS),
    (str(TOO_BIG_FOR_AN_INTEGER_COLUMN), None),
    ("9" * 5000, None),
    ("299", None),
    ("300.5", None),
    ("every day", None),
    ('{"seconds": 3600}', None),
    ("", None),
    (None, None),
])
def test_a_saved_value_is_read_by_the_same_rule(text, expected):
    assert stored_interval(text) == expected


# --- the API --------------------------------------------------------------

@pytest.mark.parametrize("interval", [
    299, MAX_INTERVAL_SECONDS + 1, TOO_BIG_FOR_AN_INTEGER_COLUMN, float("inf"), float("nan"), "3600", None,
])
def test_an_update_to_a_schedule_outside_the_range_is_refused(interval):
    body = {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": interval}}
    assert actions_routes._validate_trigger_config(body) == (None, INTERVAL_ERROR)


def test_an_update_to_a_schedule_inside_the_range_is_saved_as_whole_seconds():
    body = {"trigger_type": "on_schedule", "trigger_config": {"interval_seconds": 3600.0, "other": 1}}
    assert actions_routes._validate_trigger_config(body) == ({"interval_seconds": 3600}, None)


def test_the_error_names_both_ends_of_the_range():
    assert str(MIN_INTERVAL_SECONDS) in INTERVAL_ERROR and str(MAX_INTERVAL_SECONDS) in INTERVAL_ERROR


# --- the scheduler --------------------------------------------------------

def test_the_scheduler_query_does_not_cast_the_saved_interval():
    # The rule is applied in Python, to each Action.
    assert "::int" not in scheduler._ACTIONS_QUERY
    assert "a.trigger_config->>'interval_seconds' AS interval_seconds" in scheduler._ACTIONS_QUERY


def _row(action_id, interval_text):
    # id, org_id, created_by, system_key, interval (text), last_run_at, is_system, created_at, marked_monitor, muted_until, is_part
    return (action_id, "org-1", "user-1", None, interval_text, None, False, None, False, None, False)


@pytest.fixture
def scheduled(monkeypatch):
    """Run one scheduler pass over the given rows; returns the ids it started."""
    import celery_config

    # A fresh copy of the module whose tasks keep their bodies: in CI Celery is
    # stubbed, and @celery_app.task would replace the task with a MagicMock.
    monkeypatch.setattr(celery_config.celery_app, "task", lambda *_a, **_k: (lambda fn: fn))
    spec = importlib.util.spec_from_file_location("action_scheduler_under_test", scheduler.__file__)
    under_test = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(under_test)

    def run(rows, has_room=True):
        cur = MagicMock()
        cur.fetchall.side_effect = [[("user-1", "org-1")], rows]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur

        @contextmanager
        def admin_connection():
            yield conn

        started = []
        monkeypatch.setattr(under_test.db_pool, "get_admin_connection", admin_connection)
        monkeypatch.setattr(under_test, "set_rls_context", lambda *a, **k: True)
        monkeypatch.setattr(under_test, "reassign_actions_to_admin", lambda *a, **k: False)
        monkeypatch.setattr(under_test, "_has_room", lambda user_id: has_room)
        monkeypatch.setattr(executor, "dispatch_action",
                            lambda action_id, user_id, trigger_context: started.append(action_id))
        under_test.run_scheduled_actions()
        return started
    return run


@pytest.mark.parametrize("bad", [
    str(TOO_BIG_FOR_AN_INTEGER_COLUMN), "9" * 40, "every day", "300.5", '{"seconds": 3600}', "", None, "60",
])
def test_an_action_with_an_interval_outside_the_rule_is_skipped_and_the_rest_start(scheduled, bad):
    assert scheduled([_row("bad", bad), _row("good", "300")]) == ["good"]


def test_an_action_with_a_usable_interval_that_never_ran_is_started(scheduled):
    assert scheduled([_row("a", "300"), _row("b", str(MAX_INTERVAL_SECONDS))]) == ["a", "b"]


def _monitor_row(action_id, created_at=None, is_part=False, interval="300"):
    return (action_id, "org-1", "user-1", None, interval, None, False, created_at, True, None, is_part)


def test_a_monitor_waits_while_its_owner_is_over_the_background_chat_cap(scheduled, monkeypatch):
    # It is not asked to start, so it takes no slot and stays due. Other Actions are not held back.
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert scheduled([_monitor_row("monitor"), _row("action", "300")], has_room=False) == ["action"]


def test_a_monitor_starts_once_there_is_room(scheduled, monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert scheduled([_monitor_row("monitor")], has_room=True) == ["monitor"]


def test_the_first_runs_of_a_systems_parts_spread_over_their_interval(scheduled, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("MONITORING_VERSION", "actions")
    now = datetime.now(timezone.utc)
    parts = ["part-%d" % n for n in range(40)]
    # Just made, hardly any is due; half a day on about half are; a day on, all. A hand-made one never waits.
    started = lambda age: scheduled([_monitor_row(p, now - age, True, "86400") for p in parts])  # noqa: E731
    assert len(started(timedelta(0))) == 0
    assert 8 < len(started(timedelta(hours=12))) < 32
    assert started(timedelta(hours=24)) == parts
    assert scheduled([_monitor_row("by-hand", now, False, "86400")]) == ["by-hand"]
