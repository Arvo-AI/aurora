"""When a heartbeat starts the monitor's run (DEV-1880, step 3): the decision, with no database."""
import pytest

from services.actions.monitor_wake import OFF, RECOVERED, paused, struck, wake_decision


def _answers(**status):
    return [{"name": name, "status": s} for name, s in status.items()]


def _decide(answers, seen=(), wake_at=1, incident=False):
    asked = []

    def incident_open():
        asked.append(True)
        return incident

    decision = wake_decision(answers, list(seen), wake_at, incident_open)
    return decision, asked


def test_all_healthy_starts_nothing():
    decision, _ = _decide(_answers(a="pass", b="pass"))
    assert decision.kind is None
    assert decision.seen_otherwise == []


@pytest.mark.parametrize("status", ["fail", "error"])
def test_a_check_that_is_off_or_could_not_run_starts_the_run(status):
    decision, _ = _decide(_answers(a="pass", b=status))
    assert decision.kind == OFF
    assert decision.trigger_context() == {
        "source": "checks", "off": ["b"] if status == "fail" else [], "could_not_run": ["b"] if status == "error" else [],
        "read": {"b": ""} if status == "fail" else {}, "saved": "",
    }
    assert decision.seen_if_started == ["b"]
    # Not started: nothing is added, and the next heartbeat tries again.
    assert decision.seen_otherwise == []


def test_a_check_that_stays_off_starts_no_second_run():
    decision, _ = _decide(_answers(a="fail"), seen=["a"])
    assert decision.kind is None
    assert decision.seen_otherwise == ["a"]


def test_a_second_check_going_off_starts_a_run_and_both_are_seen_after():
    decision, _ = _decide(_answers(a="fail", b="fail", c="pass"), seen=["a"])
    assert decision.kind == OFF
    assert decision.off == ["a", "b"]
    assert decision.seen_if_started == ["a", "b"]


def test_a_check_that_read_healthy_and_goes_off_again_starts_a_run_again():
    decision, _ = _decide(_answers(a="pass"), seen=["a"])
    assert decision.seen_otherwise == []
    decision, _ = _decide(_answers(a="fail"), seen=decision.seen_otherwise)
    assert decision.kind == OFF


def test_a_check_no_longer_in_the_list_is_forgotten():
    decision, _ = _decide(_answers(a="fail"), seen=["a", "gone"])
    assert decision.seen_otherwise == ["a"]


def test_wake_at_two_needs_two_new_checks():
    assert _decide(_answers(a="fail", b="pass"), wake_at=2)[0].kind is None
    assert _decide(_answers(a="fail", b="error"), wake_at=2)[0].kind == OFF


# --- the recovery wake ----------------------------------------------------------------------------

def test_the_checks_that_went_off_reading_healthy_with_an_incident_open_start_a_run():
    decision, _ = _decide(_answers(a="pass", b="pass"), seen=["a", "b"], incident=True)
    assert decision.kind == RECOVERED
    assert decision.trigger_context() == {"source": "checks", "recovered": ["a", "b"]}
    assert decision.seen_if_started == []
    # Not started: seen is kept, so the next heartbeat asks again.
    assert decision.seen_otherwise == ["a", "b"]


def test_with_no_incident_open_a_recovery_starts_nothing_and_seen_is_cleared():
    decision, _ = _decide(_answers(a="pass"), seen=["a"], incident=False)
    assert decision.kind is None
    assert decision.seen_otherwise == []


def test_one_check_recovering_while_another_lingers_off_is_a_recovery():
    # Seen on the stack: a warning-events check stays off for an hour after the fix.
    decision, _ = _decide(_answers(a="pass", b="fail"), seen=["a", "b"], incident=True)
    assert decision.kind == RECOVERED
    assert decision.recovered == ["a"]
    assert decision.seen_if_started == ["b"]
    assert decision.seen_otherwise == ["a", "b"]


def test_nothing_recovering_asks_nothing_about_the_incident():
    decision, asked = _decide(_answers(a="fail", b="fail"), seen=["a", "b"], incident=True)
    assert decision.kind is None
    assert asked == []


def test_nothing_was_seen_so_nothing_recovered():
    decision, asked = _decide(_answers(a="pass"), seen=[], incident=True)
    assert decision.kind is None
    assert asked == []


def test_a_new_check_off_wins_over_a_recovery():
    decision, _ = _decide(_answers(a="pass", b="fail"), seen=["a"], incident=True)
    assert decision.kind == OFF
    assert decision.off == ["b"]


# --- the wall: the run is told nothing ------------------------------------------------------------

def test_a_run_started_by_checks_gets_the_same_prompt_as_a_timed_run():
    from services.actions.executor import build_action_prompt

    action = {"id": "a1", "name": "m", "instructions": "Tell me if orders stop", "mode": "ask",
              "trigger_config": {"monitor": True, "interval_seconds": 3600}}
    timed = build_action_prompt(action, {"source": "schedule"}, "STUDY", None)
    for context in ({"source": "checks", "off": ["orders"], "could_not_run": ["web"],
                     "read": {"orders": "0 orders in 15 minutes"}, "saved": "2026-12-22T10:00:00+00:00"},
                    {"source": "checks", "recovered": ["orders"]}):
        assert build_action_prompt(action, context, "STUDY", None) == timed


# --- strikes (step 4) ----------------------------------------------------------------------------

def test_ok_gives_each_check_that_was_off_one_strike():
    assert struck({}, ["a", "b", "a"], "ok", {"a", "b", "c"}) == {"a": 1, "b": 1}
    assert struck({"a": 1, "c": 1}, ["a"], "ok", {"a", "b", "c"}) == {"a": 2, "c": 1}


@pytest.mark.parametrize("verdict", ["problem", "unsure"])
def test_problem_or_unsure_clears_only_the_checks_that_were_off(verdict):
    assert struck({"a": 1, "c": 1}, ["a"], verdict, {"a", "c"}) == {"c": 1}


def test_no_verdict_changes_nothing_and_gone_checks_are_forgotten():
    assert struck({"a": 1, "gone": 3}, ["a"], None, {"a"}) == {"a": 1}
    assert struck({"a": 1}, ["gone"], "ok", {"a"}) == {"a": 1}


@pytest.mark.parametrize("bad", [None, [], "x", {"a": "2"}, {"a": None}])
def test_strikes_that_are_not_counts_are_dropped(bad):
    assert struck(bad, ["b"], "ok", {"a", "b"}) == {"b": 1}
    assert paused(bad) == set()


def test_two_strikes_pause_a_check():
    assert paused({"a": 1, "b": 2, "c": 5}) == {"b", "c"}


def test_a_paused_check_starts_nothing_and_is_no_longer_seen():
    decision = wake_decision(_answers(a="fail", b="pass"), [], 1, lambda: False, {"a"})
    assert decision.kind is None
    decision = wake_decision(_answers(a="fail", b="fail"), ["a"], 1, lambda: False, {"a"})
    assert (decision.kind, decision.off, decision.seen_if_started) == (OFF, ["b"], ["b"])


def test_a_paused_check_reading_healthy_is_not_a_recovery():
    decision = wake_decision(_answers(a="pass"), ["a"], 1, lambda: True, {"a"})
    assert decision.kind is None


def test_a_paused_check_does_not_count_toward_wake_at():
    decision = wake_decision(_answers(a="fail", b="fail"), [], 2, lambda: False, {"a"})
    assert decision.kind is None
