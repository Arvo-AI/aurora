"""When a heartbeat starts the monitor's run (DEV-1880, step 3): the decision, with no database."""
import pytest

from services.actions.monitor_wake import OFF, RECOVERED, SKIPPED, connection, paused, provider_of, struck, triage, wake_decision


def _answers(**status):
    return [{"name": name, "status": s} for name, s in status.items()]


def _decide(answers, seen=(), incident=False):
    asked = []

    def incident_open():
        asked.append(True)
        return incident

    decision = wake_decision(answers, list(seen), incident_open)
    return decision, asked


def test_all_healthy_starts_nothing():
    decision, _ = _decide(_answers(a="pass", b="pass"))
    assert decision.kind is None
    assert decision.seen_otherwise == []


def test_a_check_that_is_off_starts_the_run():
    decision, _ = _decide(_answers(a="pass", b="fail"))
    assert decision.kind == OFF
    assert decision.trigger_context() == {"source": "checks", "off": ["b"], "lost": [], "read": {"b": ""}, "saved": ""}
    assert decision.seen_if_started == ["b"]
    # Not started: nothing is added, and the next heartbeat tries again.
    assert decision.seen_otherwise == []


@pytest.mark.parametrize("status", ["error", SKIPPED])
def test_a_check_that_could_not_run_or_was_skipped_starts_nothing(status):
    decision, _ = _decide(_answers(a="pass", b=status))
    assert decision.kind is None


@pytest.mark.parametrize("status", ["error", SKIPPED])
def test_a_check_that_went_off_and_then_cannot_run_is_still_seen(status):
    # It has not read healthy, so it must not start a second run when it runs again and is still off.
    decision, _ = _decide(_answers(a=status), seen=["a"], incident=True)
    assert (decision.kind, decision.seen_otherwise) == (None, ["a"])


def test_a_lost_connection_starts_one_run_that_names_it():
    decision = wake_decision(_answers(a="error", b="pass"), [], lambda: False, None, ["aws"])
    assert decision.kind == OFF
    assert decision.trigger_context() == {"source": "checks", "off": [], "lost": ["aws"], "read": {}, "saved": ""}


def test_a_check_that_could_not_run_twice_counts_as_off():
    answers = [{"name": "a", "status": "error", "detail": "not found"}, {"name": "b", "status": "pass"}]
    decision = wake_decision(answers, [], lambda: False, broken=["a"])
    assert (decision.kind, decision.off, decision.read) == (OFF, ["a"], {"a": "not found"})
    # Once its run has started, it starts no other while it still cannot run.
    assert wake_decision(answers, decision.seen_if_started, lambda: False, broken=["a"]).kind is None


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
    for context in ({"source": "checks", "off": ["orders"], "lost": ["aws"],
                     "read": {"orders": "0 orders in 15 minutes"}, "saved": "2026-12-22T10:00:00+00:00"},
                    {"source": "checks", "recovered": ["orders"]},
                    {"source": "second_look"}):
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
    decision = wake_decision(_answers(a="fail", b="pass"), [], lambda: False, {"a"})
    assert decision.kind is None
    decision = wake_decision(_answers(a="fail", b="fail"), ["a"], lambda: False, {"a"})
    assert (decision.kind, decision.off, decision.seen_if_started) == (OFF, ["b"], ["b"])


def test_a_paused_check_reading_healthy_is_not_a_recovery():
    decision = wake_decision(_answers(a="pass"), ["a"], lambda: True, {"a"})
    assert decision.kind is None


def test_a_recovery_is_not_lost_when_another_check_goes_off_and_its_run_cannot_start():
    # a went off earlier and reads healthy now; b goes off, but its run does not start.
    decision, _ = _decide(_answers(a="pass", b="fail"), seen=["a"], incident=True)
    assert decision.kind == OFF
    assert decision.seen_otherwise == ["a"]
    # Next heartbeat, with b healthy again: a's recovery run is still asked for.
    decision, _ = _decide(_answers(a="pass", b="pass"), seen=decision.seen_otherwise, incident=True)
    assert (decision.kind, decision.recovered) == (RECOVERED, ["a"])


# --- checks that cannot run -----------------------------------------------------------------------

_ON_AWS = [{"name": "a", "provider": "aws", "command": "x"}, {"name": "b", "provider": "aws", "command": "y"},
           {"name": "k", "provider": "onprem_kubectl", "target": "c1", "command": "get pods"}]


def _ran(reached=False, **status):
    return [{"name": name, "status": s, "reached": reached} for name, s in status.items()]


def test_the_first_time_a_check_cannot_run_is_only_counted():
    assert triage(_ON_AWS, _ran(a="error", b="pass", k="pass"), {}) == ({"a": 1}, [], [])


def test_twice_in_a_row_a_check_is_handed_to_the_fixer_and_running_again_forgets_it():
    assert triage(_ON_AWS, _ran(a="error", b="pass", k="pass"), {"a": 1}) == ({"a": 2}, [], ["a"])
    assert triage(_ON_AWS, _ran(a="fail", b="pass", k="pass"), {"a": 2}) == ({}, [], [])


def test_every_check_of_a_connection_unreached_twice_is_a_lost_connection_not_work_for_the_fixer():
    count, lost, broken = triage(_ON_AWS, _ran(a="error", b="error", k="pass"), {"a": 1, "b": 4})
    assert (count, lost, broken) == ({"a": 2, "b": 5}, ["aws"], [])
    # One of them only just failed: not yet.
    assert triage(_ON_AWS, _ran(a="error", b="error", k="pass"), {"a": 1})[1:] == ([], ["a"])


def test_checks_that_reached_it_and_failed_there_are_broken_checks_on_a_connection_that_works():
    # A rename: every check gets NotFound from the cluster it reached.
    count, lost, broken = triage(_ON_AWS, _ran(True, a="error", b="error", k="pass"), {"a": 1, "b": 1})
    assert (lost, broken) == ([], ["a", "b"])


def test_a_skipped_check_keeps_its_count_and_decides_nothing_about_its_connection():
    laptop = [{"name": "l", "provider": "laptop", "command": "kubectl get pods"}]
    assert triage(laptop, _ran(l=SKIPPED), {"l": 1}) == ({"l": 1}, [], [])
    assert triage(laptop, _ran(l=SKIPPED), {}) == ({}, [], [])
    # A lost connection whose checks are all skipped has not come back.
    assert triage(laptop, _ran(l=SKIPPED), {"l": 2}, ["laptop"]) == ({"l": 2}, ["laptop"], [])
    assert triage(laptop, _ran(l="pass"), {"l": 2}, ["laptop", "gone"])[1] == []


@pytest.mark.parametrize("bad", [None, [], "x", {"a": "2"}])
def test_counts_that_are_not_counts_start_again(bad):
    assert triage(_ON_AWS, _ran(a="error", b="pass", k="pass"), bad)[0] == {"a": 1}


def test_a_check_reads_through_its_provider_and_target_its_mcp_server_or_its_tool():
    assert connection({"provider": "aws", "target": "", "command": "x"}) == "aws"
    assert connection({"provider": "onprem_kubectl", "target": "c1", "command": "x"}) == "onprem_kubectl c1"
    assert connection({"tool": "mcp_call_tool", "args": {"server": "linear", "tool": "list_issues"}}) == "mcp:linear"
    assert connection({"tool": "a_tool_no_connector_owns", "args": {}}) == "a_tool_no_connector_owns"
    assert provider_of("onprem_kubectl c1") == "onprem_kubectl"
    # The notice's key has the table's 32 characters, and is not the older checks' key for the provider.
    from services.actions.monitor_wake import notice_key
    assert notice_key("onprem_kubectl c1") != notice_key("onprem_kubectl c2")  # one notice per cluster
    assert notice_key("onprem_kubectl c1").startswith("monitor:")
    assert len(notice_key("mcp:" + "x" * 80)) == 32
