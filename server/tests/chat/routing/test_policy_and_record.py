"""How the org's record of past runs changes the plan for the next alert."""

from __future__ import annotations

import random

import pytest

from chat.backend.agent.routing.config import RoutingSettings
from chat.backend.agent.routing import recorder
from chat.backend.agent.routing.judge import judge_draft, parse_verdict
from chat.backend.agent.routing.middleware import RoutingTrace
from chat.backend.agent.routing.plan import Plan, PlanMode
from chat.backend.agent.routing.policy import choose_plan
from chat.backend.agent.routing.record import incident_class, run_score, tally
from chat.backend.agent.routing.savings import project_routing, run_cost
from chat.backend.agent.routing.tiers import Tiers

HAIKU, FLASH, OPUS = "anthropic/claude-haiku-5.5", "google/gemini-3.5-flash-lite", "anthropic/claude-opus-5.5"
TIERS = Tiers(OPUS, (HAIKU,))
CLASS = "grafana:kubepodcrashlooping"
ON = RoutingSettings(enabled=True, audit_rate=0.0)


def reviewed(verdict, model=HAIKU, cls=CLASS, **extra):
    return {
        "cheap_model": model, "incident_class": cls, "source": "grafana", "verdict": verdict,
        "handoff_reason": "gather_complete", "concluded_by": "strong", "feedback": None, **extra,
    }


def decide(rows, settings=ON, tiers=TIERS, severity="high", seed=1, cls=CLASS):
    return choose_plan(
        settings, tiers, incident_class_key=cls, source="grafana", severity=severity,
        rows=rows, rng=random.Random(seed),
    )


def test_alerts_that_differ_only_in_ids_share_a_class():
    a = incident_class("grafana", "KubePodCrashLooping: pod worker-5c8d7f9b6-qw4rt in shop (14 restarts in 50m)")
    b = incident_class("grafana", "KubePodCrashLooping: pod worker-77f9d4c6b8-zx91k in shop (3 restarts in 5m)")
    c = incident_class("grafana", "KubePodCrashLooping: pod api-5c8d7f9b6-qw4rt in shop (14 restarts in 50m)")
    d = incident_class("datadog", "KubePodCrashLooping: pod worker-5c8d7f9b6-qw4rt in shop (14 restarts in 50m)")
    assert a == b
    assert len({a, c, d}) == 3
    assert incident_class("grafana", "[FIRING:2] HighErrorRate [critical] service=api") == incident_class(
        "grafana", "[FIRING:1] HighErrorRate [warning] service=api"
    )


@pytest.mark.parametrize(
    "one,other",
    [
        ("HTTP 401 error rate for checkout", "HTTP 503 error rate for checkout"),
        ("checkout IPv4 failures", "checkout IPv6 failures"),
        ("checkout p50 latency high", "checkout p99 latency high"),
    ],
)
def test_alerts_about_different_failures_do_not_share_a_class(one, other):
    assert incident_class("grafana", one) != incident_class("grafana", other)


def test_a_replaced_pod_keeps_its_class_even_with_an_all_letter_suffix():
    a = incident_class("grafana", "worker-7cc8f6b7df-abcde crash looping")
    b = incident_class("grafana", "worker-5b7dc7958f-fghjk crash looping")
    assert a == b


def test_first_alert_of_a_kind_gets_a_strong_conclusion():
    plan = decide([])
    assert plan.mode is PlanMode.GATHER_THEN_CONCLUDE
    assert (plan.cheap_model, plan.strong_model) == (HAIKU, OPUS)


def test_cheap_model_concludes_alone_after_seven_confirmed_drafts_not_six():
    assert decide([reviewed("confirmed")] * 6).mode is PlanMode.GATHER_THEN_CONCLUDE
    plan = decide([reviewed("confirmed")] * 7)
    assert plan.mode is PlanMode.CHEAP_SOLO
    assert not plan.audit
    assert "7 of its last 7" in plan.reason


def test_a_record_on_other_alerts_does_not_earn_solo_here():
    rows = [reviewed("confirmed", cls="grafana:highlatency")] * 20
    assert decide(rows).mode is PlanMode.GATHER_THEN_CONCLUDE


def test_one_overturned_audit_takes_solo_away():
    rows = [reviewed("overturned")] + [reviewed("confirmed")] * 7
    assert decide(rows).mode is PlanMode.GATHER_THEN_CONCLUDE


def test_the_newest_failure_takes_solo_away_whatever_the_record_before_it():
    # Reported on the PR: at 29 of 30 the tally still clears the bar.
    overturned_audit = [reviewed("overturned")] + [reviewed("confirmed")] * 29
    marked_wrong = [reviewed(None, concluded_by="cheap", feedback="wrong")] + [reviewed("confirmed")] * 29
    for rows in (overturned_audit, marked_wrong):
        assert all(decide(rows, seed=s).mode is PlanMode.GATHER_THEN_CONCLUDE for s in range(50))


def test_solo_comes_back_after_five_conclusions_in_a_row_hold():
    failure = [reviewed("overturned")] + [reviewed("confirmed")] * 25
    assert decide([reviewed("confirmed")] * 4 + failure).mode is PlanMode.GATHER_THEN_CONCLUDE
    assert decide([reviewed("confirmed")] * 5 + failure).mode is PlanMode.CHEAP_SOLO


def test_refined_drafts_alone_never_earn_solo():
    assert decide([reviewed("refined")] * 30).mode is PlanMode.GATHER_THEN_CONCLUDE


def test_critical_alerts_always_get_a_strong_conclusion():
    plan = decide([reviewed("confirmed")] * 12, severity="critical")
    assert plan.mode is PlanMode.GATHER_THEN_CONCLUDE
    assert "critical" in plan.reason


def test_org_can_forbid_solo_runs():
    settings = RoutingSettings(enabled=True, allow_cheap_solo=False)
    assert decide([reviewed("confirmed")] * 12, settings=settings).mode is PlanMode.GATHER_THEN_CONCLUDE


def test_audit_rate_sends_a_share_of_solo_runs_to_review():
    settings = RoutingSettings(enabled=True, audit_rate=0.25)
    rows = [reviewed("confirmed")] * 10
    audited = sum(decide(rows, settings=settings, seed=s).audit for s in range(400))
    assert 70 <= audited <= 130


def test_cheap_model_that_keeps_failing_is_taken_off_that_kind_of_alert():
    rows = [reviewed(None, handoff_reason="repeated_tool_call")] * 6
    modes = [decide(rows, seed=s).mode for s in range(200)]
    strong_only = modes.count(PlanMode.STRONG_ONLY)
    # Mostly strong-only, with an occasional retry so recovery gets noticed.
    assert 160 <= strong_only < 200
    assert decide(rows, cls="grafana:other").mode is PlanMode.GATHER_THEN_CONCLUDE


def test_between_two_cheap_models_the_one_whose_drafts_hold_gets_the_work():
    tiers = Tiers(OPUS, (HAIKU, FLASH))
    rows = [reviewed("confirmed", model=FLASH)] * 5 + [reviewed("overturned", model=HAIKU)] * 5
    picks = [decide(rows, tiers=tiers, seed=s).cheap_model for s in range(200)]
    assert picks.count(FLASH) > 180
    # The weaker one is still tried now and then.
    untested = [decide([], tiers=tiers, seed=s).cheap_model for s in range(200)]
    assert 60 < untested.count(HAIKU) < 140


def test_only_the_newest_runs_count():
    old_failures = [reviewed("overturned")] * 40
    rows = [reviewed("confirmed")] * 30 + old_failures
    assert tally(rows).runs == 30
    assert decide(rows).mode is PlanMode.CHEAP_SOLO


@pytest.mark.parametrize(
    "row,expected",
    [
        (reviewed("confirmed"), 1.0),
        (reviewed("refined"), 0.5),
        (reviewed("overturned"), 0.0),
        (reviewed(None, handoff_reason="cheap_model_error"), 0.0),
        # Ran out of budget: it never got to a conclusion, and the takeover cost more than no routing.
        (reviewed(None, handoff_reason="gather_step_budget"), 0.0),
        # Concluded alone, nobody reviewed it.
        (reviewed(None, concluded_by="cheap"), None),
        (reviewed(None, concluded_by="cheap", feedback="right"), 1.0),
        (reviewed(None, concluded_by="cheap", feedback="wrong"), 0.0),
        # The strong model agreed with the draft and a person marked the answer wrong.
        (reviewed("confirmed", feedback="wrong"), 0.0),
        (reviewed("refined", feedback="wrong"), 0.0),
        (reviewed("confirmed", feedback="right"), 1.0),
    ],
)
def test_what_one_run_says_about_the_cheap_model(row, expected):
    assert run_score(row) == expected


def test_a_person_marking_solo_runs_wrong_ends_solo():
    rows = [reviewed(None, concluded_by="cheap", feedback="wrong")] * 2 + [reviewed("confirmed")] * 7
    assert decide(rows).mode is PlanMode.GATHER_THEN_CONCLUDE


def test_answers_marked_wrong_by_people_keep_the_cheap_model_reviewed():
    # Reported on the PR: eight strong-reviewed runs all marked wrong scored 8 of 8.
    rows = [reviewed("confirmed", feedback="wrong")] * 8
    assert tally(rows).held == 0
    assert all(decide(rows, seed=s).mode is not PlanMode.CHEAP_SOLO for s in range(50))


def price(input_tokens, output_tokens, model, *, cached_input_tokens=0, cache_write_tokens=0):
    """Opus: $4 in / $20 out / $0.20 cached per million, writes at 1.25x. Haiku: a fifth of that."""
    plain = input_tokens - cached_input_tokens - cache_write_tokens
    cost = (plain * 4 + cached_input_tokens * 0.2 + cache_write_tokens * 5 + output_tokens * 20) / 1e6
    return cost if model == OPUS else cost / 5


def call(phase, cost, inp=50_000, out=1_000, read=48_000, write=2_000):
    return {
        "routing_phase": phase, "input_tokens": inp, "output_tokens": out,
        "cache_read_tokens": read, "cache_write_tokens": write, "estimated_cost": cost,
    }


def test_baseline_reprices_gathering_on_the_strong_model_and_leans_low():
    calls = [call("gather", 0.001)] * 10 + [
        call("conclude", 0.30, read=0, write=50_000),   # uncached read of the hand-off
        call("conclude", 0.04),                         # a verification step
        call("conclude", 0.05),                         # the final answer
        call("routing_verdict", 0.0002, inp=2_000, out=20, read=0, write=0),
    ]
    cost = run_cost(calls, OPUS, price=price)

    one_gather_step_on_strong = (48_000 * 0.2 + 2_000 * 5 + 1_000 * 20) / 1e6
    final_answer_cached = (50_000 * 0.2 + 1_000 * 20) / 1e6
    assert cost.actual == pytest.approx(0.01 + 0.30 + 0.04 + 0.05 + 0.0002)
    # The hand-off read and the extra verification step are not in the baseline.
    assert cost.baseline == pytest.approx(10 * one_gather_step_on_strong + final_answer_cached)


def test_solo_run_baseline_is_every_step_on_the_strong_model():
    cost = run_cost([call("gather", 0.001)] * 4, OPUS, price=price)
    assert cost.baseline == pytest.approx(4 * (48_000 * 0.2 + 2_000 * 5 + 1_000 * 20) / 1e6)
    assert cost.saved > 0


def test_larger_strong_model_than_the_rca_model_shows_as_a_cost_not_a_saving():
    # RCA ran on Haiku before; the operator added Opus for conclusions.
    calls = [call("gather", 0.002)] * 4 + [call("conclude", 0.25, read=0, write=50_000)]
    cost = run_cost(calls, HAIKU, price=price)
    assert cost.actual == pytest.approx(0.258)
    assert cost.saved < 0


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("Not confirmed.\nFinal disproves the draft.", (None, "")),
        ("The draft is confirmed", (None, "")),
        ("confirmed\nno difference", ("confirmed", "no difference")),
        ("**Refined**\nFINAL adds the missing index as a cause.", ("refined", "FINAL adds the missing index as a cause.")),
        ("Overturned", ("overturned", "")),
        ("I think they agree.", (None, "")),
        ("", (None, "")),
    ],
)
def test_verdict_reply_parsing(reply, expected):
    assert parse_verdict(reply) == expected


def test_verdict_is_skipped_without_both_texts_and_survives_a_failed_call():
    def boom(prompt):
        raise RuntimeError("throttled")

    assert judge_draft("", "final", invoke=boom) == (None, "")
    assert judge_draft("draft", "final", invoke=boom) == (None, "")
    seen = {}
    verdict = judge_draft("draft says OOM", "final says OOM", invoke=lambda p: seen.setdefault("p", p) and "confirmed")
    assert "draft says OOM" in seen["p"]
    assert "final says OOM" in seen["p"]
    assert verdict == ("confirmed", "")


def test_a_long_final_keeps_its_closing_conclusion_in_front_of_the_judge():
    evidence = "Evidence line. " * 600   # about 9,000 characters
    seen = []
    judge_draft("draft", evidence + "Conclusion: the cause is a bad deploy.", invoke=lambda p: seen.append(p) or "confirmed")
    judge_draft("draft", evidence + "Conclusion: the cause is a full disk.", invoke=lambda p: seen.append(p) or "confirmed")
    assert "bad deploy" in seen[0]
    assert "full disk" in seen[1]
    assert seen[0] != seen[1]


class _State:
    user_id, session_id, incident_id = "u-1", "s-1", None


def _finalize(monkeypatch, trace, calls=()):
    saved = []
    monkeypatch.setattr(recorder.store, "run_usage", lambda *a: list(calls))
    monkeypatch.setattr(recorder.store, "insert_run", lambda user_id, row: saved.append(row) or True)
    recorder.finalize(_State(), trace, usage_after_id=0, provider_mode="bedrock", completed=True)
    return saved[0]


def test_strong_only_run_is_recorded_as_concluded_by_the_strong_model(monkeypatch):
    trace = RoutingTrace(plan=Plan(mode=PlanMode.STRONG_ONLY, strong_model=OPUS, baseline_model=OPUS))
    row = _finalize(monkeypatch, trace, [call("conclude", 0.4)])
    assert (row["concluded_by"], row["cheap_model"]) == ("strong", None)
    assert row["actual_cost"] == row["baseline_cost"] == 0.4


def test_a_run_that_could_not_be_saved_is_not_reported_as_saved(monkeypatch):
    trace = RoutingTrace(plan=Plan(mode=PlanMode.STRONG_ONLY, strong_model=OPUS))
    monkeypatch.setattr(recorder.store, "run_usage", lambda *a: [])
    monkeypatch.setattr(recorder.store, "insert_run", lambda user_id, row: False)
    assert recorder.finalize(_State(), trace, usage_after_id=0, provider_mode=None, completed=True) is None


def test_the_verdict_is_written_by_the_strong_model(monkeypatch):
    import chat.backend.agent.providers as providers
    import chat.backend.agent.utils.llm_usage_tracker as tracker

    built = []
    monkeypatch.setattr(providers, "create_chat_model", lambda model, **kw: built.append(model) or object())
    monkeypatch.setattr(tracker, "tracked_invoke", lambda llm, prompt, **kw: "confirmed\nno difference")
    trace = RoutingTrace(
        plan=Plan(mode=PlanMode.GATHER_THEN_CONCLUDE, strong_model=OPUS, cheap_model=HAIKU, baseline_model=OPUS),
        draft="OOM", final="OOM, raise the limit", concluded_by="strong",
    )
    row = _finalize(monkeypatch, trace)
    assert built == [OPUS]
    assert row["verdict"] == "confirmed"


def two_model_price(input_tokens, output_tokens, model, *, cached_input_tokens=0, cache_write_tokens=0):
    """Opus $4/$20/$0.20, Haiku $0.10/$0.50/$0.01 per million, writes at 1.25x."""
    scale = 1.0 if model == OPUS else 0.025
    plain = input_tokens - cached_input_tokens - cache_write_tokens
    return scale * (plain * 4 + cached_input_tokens * 0.2 + cache_write_tokens * 5 + output_tokens * 20) / 1e6


def test_projection_reprices_past_investigations_as_if_routed():
    def past(session, cost):
        return {"session_id": session, "model_name": OPUS, **call(None, cost)}

    calls = [past("s1", 0.04)] * 20 + [past("s2", 0.04)] * 10
    estimate = project_routing(calls, strong_model=OPUS, cheap_model=HAIKU, price=two_model_price)

    step_on_opus = (48_000 * 0.2 + 2_000 * 5 + 1_000 * 20) / 1e6
    conclusion = (50_000 * 5 + 1_000 * 20) / 1e6      # whole context written fresh on the strong model
    assert estimate.investigations == 2
    assert estimate.actual == pytest.approx(1.2)
    assert estimate.routed == pytest.approx(28 * step_on_opus * 0.025 + 2 * conclusion, abs=1e-4)
    assert estimate.routed < estimate.actual


def test_projection_prices_each_call_on_its_own():
    # Reported on the PR: four 40K calls were summed into one 160K request
    # and billed at the long-prompt rate no single call reaches.
    def tiered(input_tokens, output_tokens, model, *, cached_input_tokens=0, cache_write_tokens=0):
        rate = 5.0 if input_tokens > 100_000 else 1.0
        return rate * input_tokens / 1e6

    def past(tokens):
        return {"session_id": "s1", "model_name": OPUS, **call(None, 0.1, inp=tokens, out=0, read=0, write=0)}

    estimate = project_routing([past(40_000)] * 5, strong_model=OPUS, cheap_model=HAIKU, price=tiered)
    assert estimate.routed == pytest.approx(5 * 40_000 / 1e6)
