"""The fixer of a check that woke its monitor for nothing (DEV-1880, step 4): its prompt and its tool."""
import json
from types import SimpleNamespace

import pytest

from services.actions import monitor_checks, monitor_fixer
from services.actions.monitor_wake import OFF, wake_decision
from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from services.detection.assertion import Verdict

_RUN = {"action_id": "a1", "study_mark": "abcd1234", "saved": "2026-12-22T10:00:00+00:00", "fix": "events"}


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.delenv("MONITOR_CHECKS_ENABLED", raising=False)


def _check(**changed):
    check = {
        "name": "whatever-the-model-says", "provider": "onprem_kubectl", "target": "cluster-1",
        "command": "get events -n shop --field-selector type=Warning -o name",
        "expect": "lines", "op": "lte", "value": 3, "window_seconds": 0,
    }
    check.update(changed)
    return check


# --- the prompt ----------------------------------------------------------------------------------

@pytest.mark.parametrize("assertion, words", [
    ({"expect": "number", "op": "gte", "value": 1.0}, "the output, read as a number, is at least 1"),
    ({"expect": "number", "op": "lt", "value": 0.5}, "the output, read as a number, is less than 0.5"),
    ({"expect": "lines", "op": "lte", "value": 3}, "the number of non-empty lines is at most 3"),
    ({"expect": "number", "op": "ne", "value": 0}, "the output, read as a number, is anything but 0"),
    ({"expect": "text", "op": "contains", "value": "Running"}, 'the output contains "Running"'),
    ({"expect": "text", "op": "not_contains", "value": "Error"}, 'the output does not contain "Error"'),
    ({"expect": "text", "op": "empty", "value": None}, "the output is empty"),
    ({"expect": "text", "op": "not_empty"}, "the output is not empty"),
    (None, "(unknown)"),
])
def test_the_healthy_answer_is_said_in_words(assertion, words):
    assert monitor_fixer.passes_when(assertion) == words


def test_the_fixer_is_given_the_approved_prompt_with_the_check_filled_in():
    check = {"name": "events", "command": "get events -n shop", "assertion": {"expect": "lines", "op": "lte", "value": 3}}
    prompt = monitor_fixer.fixer_prompt("Tell me if orders stop\n", check, "7", "VERDICT: OK orders are flowing.")
    assert prompt.startswith("You look after one check of an Aurora monitor.\n")
    assert "The person asked the monitor:\nTell me if orders stop\n" in prompt
    assert ("This check went off:\n  name: events\n  command: get events -n shop\n"
            "  it passes when: the number of non-empty lines is at most 3\n  it read: 7\n") in prompt
    assert "The monitor's run then looked and ended:\nVERDICT: OK orders are flowing.\n" in prompt
    assert prompt.endswith("Change nothing else. End with one sentence saying what you did and why.")
    assert "it read: (nothing)" in monitor_fixer.fixer_prompt("s", check, " ", "VERDICT: OK")


def test_the_fixer_is_shown_what_a_tool_check_calls():
    check = {"name": "live", "tool": "query_datadog", "args": {"resource_type": "monitors"}, "path": "length(@)",
             "assertion": {"expect": "number", "op": "eq", "value": 0}}
    prompt = monitor_fixer.fixer_prompt("s", check, "2", "VERDICT: OK")
    assert '  command: query_datadog {"resource_type": "monitors"} | path length(@)\n' in prompt


@pytest.mark.parametrize("meta, fixer", [
    ({"source": "monitor_checks", "fix": "events"}, True),
    ({"source": "monitor_checks", "action_id": "a1", "study_mark": "x"}, False),
    ({"source": "monitor_checks", "fix": ""}, False),
    ({"source": "monitor_checks", "fix": ["events"]}, False),
    ({"source": "action", "fix": "events"}, False),
    (None, False),
])
def test_only_a_checks_run_marked_with_a_check_is_a_fixer(meta, fixer):
    assert monitor_fixer.is_fixer(meta) is fixer


# --- what the heartbeat keeps for it -------------------------------------------------------------

def test_the_wake_keeps_what_each_off_check_read_and_nothing_for_the_others():
    answers = [{"name": "a", "status": STATUS_FAIL, "observed": "7" * 300, "detail": "x"},
               {"name": "b", "status": STATUS_FAIL, "observed": "", "detail": "no output"},
               {"name": "c", "status": STATUS_ERROR, "observed": "", "detail": "Forbidden"},
               {"name": "d", "status": STATUS_PASS, "observed": "1", "detail": ""}]
    decision = wake_decision(answers, [], 1, lambda: False)
    assert decision.kind == OFF
    assert decision.read == {"a": "7" * 200, "b": "no output"}
    assert decision.trigger_context()["read"] == decision.read


# --- the tool ------------------------------------------------------------------------------------

@pytest.fixture
def tool(monkeypatch):
    from chat.backend.agent.tools import monitor_checks_tool as tool
    from services.detection import execution

    t = SimpleNamespace(module=tool, verdicts={}, judged=[], replaced=[], gate={}, changed=True)
    monkeypatch.setattr(tool, "_fixer_run", lambda: dict(_RUN))
    monkeypatch.setattr(tool, "_gate_refusal", lambda user_id, check: t.gate.get(check["name"], ""))

    def judge(check, user_id, check_id, at=None, timeout=None, keep_pod=False):
        t.judged.append((check["name"], check_id))
        return t.verdicts.get(check["name"], Verdict(STATUS_PASS, observed="1"))

    monkeypatch.setattr(execution, "judge", judge)
    monkeypatch.setattr(execution, "release_pod", lambda user_id, check_id: None)

    def replace(user_id, action_id, mark, saved, name, new_check):
        t.replaced.append((action_id, mark, saved, name, new_check))
        return t.changed

    monkeypatch.setattr(monitor_fixer, "replace", replace)
    return t


def _fix(tool, check=None):
    return json.loads(tool.module.fix_monitor_check(check=check, user_id="u1"))


def test_a_corrected_check_runs_once_keeps_the_old_name_and_takes_its_place(tool):
    assert _fix(tool, _check()) == {"replaced": "events"}
    assert tool.judged == [("events", "monitor-a1")]
    (action_id, mark, saved, name, new_check), = tool.replaced
    assert (action_id, mark, saved, name) == ("a1", "abcd1234", _RUN["saved"], "events")
    assert new_check["name"] == "events"
    assert new_check["assertion"] == {"expect": "lines", "op": "lte", "value": 3}


def test_no_check_removes_it_and_runs_nothing(tool):
    assert _fix(tool) == {"removed": "events"}
    assert tool.judged == []
    assert tool.replaced[0][3:] == ("events", None)


def test_a_correction_that_is_off_right_now_is_not_saved(tool):
    tool.verdicts = {"events": Verdict(STATUS_FAIL, observed="9", detail="9 lte 3 is false")}
    answer = _fix(tool, _check())
    assert "off right now" in answer["error"]
    assert tool.replaced == []


def test_a_correction_that_cannot_run_is_not_saved(tool):
    tool.verdicts = {"events": Verdict(STATUS_ERROR, detail="NotFound", ran=True)}
    assert _fix(tool, _check())["refused"] == [{"name": "events", "why": "could not run: NotFound"}]
    assert tool.replaced == []


@pytest.mark.parametrize("changed", [
    {"command": "delete pod orders-worker-1 -n shop"},
    {"command": "get secrets -n shop"},
    {"command": "get pods -n shop -w"},
    {"provider": "laptop"},
])
def test_a_hostile_correction_is_refused_before_anything_runs(tool, changed):
    answer = _fix(tool, _check(**changed))
    assert answer["error"] == "Not saved."
    assert tool.judged == []
    assert tool.replaced == []


def test_a_correction_the_command_gate_refuses_is_never_run(tool):
    tool.gate = {"events": "blocked by org policy"}
    assert _fix(tool, _check())["refused"] == [{"name": "events", "why": "blocked by org policy"}]
    assert tool.judged == []


def test_a_list_that_changed_since_the_run_started_is_left_alone(tool):
    tool.changed = False
    assert "changed since its run started" in _fix(tool)["error"]


def test_only_a_fixers_own_run_can_change_a_check(tool, monkeypatch):
    monkeypatch.setattr(tool.module, "_fixer_run", lambda: None)
    assert "Only the run Aurora starts to fix" in _fix(tool)["error"]
    assert tool.replaced == []


def test_nothing_changes_when_checks_are_switched_off(tool, monkeypatch):
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert "turned off" in _fix(tool)["error"]
    assert tool.replaced == []


def test_the_check_comes_from_the_runs_trigger_and_never_from_the_model(monkeypatch):
    from chat.backend.agent.tools import monitor_checks_tool as tool
    import utils.cloud.cloud_utils as cloud_utils

    meta = dict(_RUN, source="monitor_checks")
    state = SimpleNamespace(trigger_source="monitor_checks", trigger_metadata=meta)
    monkeypatch.setattr(cloud_utils, "get_state_context", lambda: state)
    assert tool._fixer_run() == _RUN
    # A fixer cannot save a whole list, and a writer cannot fix.
    assert tool._writer_run() is None
    state.trigger_metadata = {"source": "monitor_checks", "action_id": "a1", "study_mark": "abcd1234"}
    assert tool._fixer_run() is None
    assert tool._writer_run() == ("a1", "abcd1234")
    state.trigger_source, state.trigger_metadata = "action", meta
    assert tool._fixer_run() is None
    state.trigger_source, state.trigger_metadata = "monitor_checks", dict(meta, saved="")
    assert tool._fixer_run() is None
    assert set(tool.FixMonitorCheckArgs.model_fields) == {"check"}


def test_the_writers_save_tool_refuses_inside_a_fixers_run(monkeypatch):
    from chat.backend.agent.tools import monitor_checks_tool as tool
    import utils.cloud.cloud_utils as cloud_utils

    state = SimpleNamespace(trigger_source="monitor_checks", trigger_metadata=dict(_RUN, source="monitor_checks"))
    monkeypatch.setattr(cloud_utils, "get_state_context", lambda: state)
    monkeypatch.setattr(monitor_checks, "save", lambda *a: pytest.fail("saved"))
    answer = json.loads(tool.save_monitor_checks(checks=[_check()], user_id="u1"))
    assert "Only the run Aurora starts to write" in answer["error"]


def test_a_fix_waits_while_the_owner_is_past_half_the_cap(monkeypatch):
    # No failure waits on a fix, so it leaves the slots to the runs that one does.
    import importlib

    task = importlib.import_module("chat.background.task")
    taken = []
    monkeypatch.setattr(task, "is_background_chat_allowed", lambda user_id: taken.append(user_id) or True)
    monkeypatch.setattr(task, "create_background_chat_session", lambda **k: pytest.fail("a fixer started"))
    monkeypatch.setattr(monitor_fixer.monitor_wake, "has_spare_room", lambda user_id: False)
    action = {"id": "a1", "name": "Watch checkout", "instructions": "Let me know if checkout breaks."}
    check = dict(name="web", provider="onprem_kubectl", target="c1", command="get pods", expect="number",
                 op="eq", value="0")
    assert monitor_fixer._start("u1", "o1", action, "mark", "saved", check, "3", "VERDICT: OK fine") == ""
    assert taken == []
