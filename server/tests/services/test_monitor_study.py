"""Every monitor studies: its first run writes the study, every later run is handed it."""
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from services.actions import executor
from services.actions import monitor_study
from services.actions.monitor_study import study_title


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


def _action(config, **changed):
    return {"id": "a1", "name": "Watch disk", "instructions": "Check disk", "trigger_config": config, **changed}


# --- which study is a monitor's ------------------------------------------------

def test_two_monitors_with_one_name_do_not_share_a_study():
    first, second = _action({}), _action({}, id="a2")
    assert study_title(first) != study_title(second)


def test_a_monitor_keeps_its_study_when_it_is_renamed():
    assert study_title(_action({})) == study_title(_action({}, name="Watch the disk on prod"))


def test_a_monitor_whose_instructions_changed_has_no_study_yet():
    before = study_title(_action({}))
    assert study_title(_action({}, instructions="Check memory")) != before
    # Space around the instructions is not a change.
    assert study_title(_action({}, instructions="  Check disk\n")) == before


def test_the_title_holds_the_id_and_not_the_name():
    title = study_title(_action({}, id="11111111-1111-4111-8111-111111111111"))
    assert title.startswith("Monitor study: 11111111-1111-4111-8111-111111111111 ")
    assert "Watch disk" not in title


def test_the_study_is_read_under_the_monitors_own_title(monkeypatch):
    read = MagicMock(return_value="  CHECK: df -h\n")
    monkeypatch.setattr(monitor_study, "get_memory_content", read)
    action = _action({})
    assert monitor_study.saved_study("u1", action) == "CHECK: df -h"
    read.assert_called_once_with("u1", "artifact", study_title(action), strict=True)


# --- the prompt ----------------------------------------------------------------


def test_first_run_prompt_asks_for_the_study():
    prompt, _ = executor.build_action_prompt(_action({"monitor": True}), {"study": True})
    assert "## Study" in prompt
    assert study_title(_action({"monitor": True})) in prompt
    assert prompt.index("## Study") < prompt.index("## Monitor")


def test_later_run_prompt_carries_the_saved_study():
    prompt, _ = executor.build_action_prompt(_action({"monitor": True}), {}, "CHECK: df -h")
    assert "CHECK: df -h" in prompt
    assert "first run of this monitor" not in prompt


def test_a_prompt_with_no_study_to_hand_over_has_no_study_section():
    prompt, _ = executor.build_action_prompt(_action({"monitor": True}), {})
    assert "## Study" not in prompt


@pytest.fixture
def rig(monkeypatch):
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(executor, "db_pool", pool)
    monkeypatch.setattr(executor, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(executor, "_create_run", lambda *a, **k: "run-1")
    monkeypatch.setattr(executor, "_update_run", lambda *a, **k: None)
    task = ModuleType("chat.background.task")
    task.is_background_chat_allowed = lambda user_id: True
    task.create_background_chat_session = MagicMock(return_value="s1")
    task.run_background_chat = MagicMock()
    monkeypatch.setitem(sys.modules, "chat.background.task", task)
    rig.cur, rig.task = cur, task
    rig.saved = MagicMock(return_value=None)
    monkeypatch.setattr(executor, "saved_study", rig.saved)
    return rig


def _dispatch(rig, config, context=None):
    rig.cur.fetchone.return_value = ("a1", "org-1", "Watch disk", "Check disk", "ask", config, True)
    executor.dispatch_action("a1", "u1", context)
    return rig.task.run_background_chat.delay.call_args.kwargs


def test_unstudied_monitor_runs_the_study(rig):
    sent = _dispatch(rig, {"monitor": True})
    assert sent["trigger_metadata"]["monitor_study"] is True
    assert "first run of this monitor" in sent["initial_message"]
    # Looked up for this monitor as it is now, and told to save under that same title.
    user_id, action = rig.saved.call_args.args
    assert (user_id, action["id"], action["instructions"]) == ("u1", "a1", "Check disk")
    assert study_title(action) in sent["initial_message"]


def test_studied_monitor_runs_from_its_study(rig):
    rig.saved.return_value = "CHECK: df -h"
    sent = _dispatch(rig, {"monitor": True})
    assert "monitor_study" not in sent["trigger_metadata"]
    assert "CHECK: df -h" in sent["initial_message"]


def test_a_monitor_studies_with_no_setting_and_cannot_be_told_not_to(rig):
    for config in ({"monitor": True}, {"monitor": True, "study": False}):
        sent = _dispatch(rig, config)
        assert sent["trigger_metadata"]["monitor_study"] is True
        assert "first run of this monitor" in sent["initial_message"]


def test_a_caller_cannot_pass_a_run_off_as_already_studied_or_as_the_study(rig):
    rig.saved.return_value = "CHECK: df -h"
    sent = _dispatch(rig, {"monitor": True}, {"study": True})
    assert "monitor_study" not in sent["trigger_metadata"]
    assert "first run of this monitor" not in sent["initial_message"]


def test_an_action_that_is_not_a_monitor_never_studies(rig):
    sent = _dispatch(rig, {"interval_seconds": 600}, {"study": True})
    rig.saved.assert_not_called()
    assert "monitor_study" not in sent["trigger_metadata"]
    assert "## Study" not in sent["initial_message"]
