"""What an org sees of routing, and what it is allowed to change."""

from __future__ import annotations

import pytest

from chat.backend.agent.routing import report

HAIKU, OPUS = "anthropic/claude-haiku-5.5", "anthropic/claude-opus-5.5"


def run(verdict="confirmed", cls="grafana:kubepodcrashlooping", actual=0.20, baseline=1.00, **extra):
    base = {
        "id": 1, "incident_id": None, "created_at": "2026-12-01T00:00:00", "incident_class": cls,
        "source": "grafana", "plan_mode": "gather_then_conclude", "audit": False,
        "cheap_model": HAIKU, "strong_model": OPUS, "plan_reason": "", "handoff_reason": "gather_complete",
        "gather_steps": 10, "conclude_steps": 1, "strong_tool_calls": 0, "concluded_by": "strong",
        "verdict": verdict, "verdict_note": None, "actual_cost": actual, "baseline_cost": baseline, "feedback": None,
    }
    base.update(extra)
    return base


def totals(actual, baseline, **counts):
    base = dict.fromkeys(("runs", "routed_runs", "reviewed", "confirmed", "refined", "overturned", "solo", "rescues"), 0)
    return {**base, "actual_cost": actual, "baseline_cost": baseline, **counts}


def test_summary_reports_a_saving_against_the_baseline():
    summary = report.summarize(totals(2.93, 7.00, runs=7, routed_runs=6))
    assert summary["saved"] == pytest.approx(4.07)
    assert summary["savedPercent"] == pytest.approx(58.1)


def test_summary_reports_an_overspend_as_a_negative_saving():
    # Reported on the PR: $1.25 spent against a $1.00 baseline showed as "Saved $0.00".
    summary = report.summarize(totals(1.25, 1.00, runs=3, routed_runs=3))
    assert summary["saved"] == pytest.approx(-0.25)
    assert summary["savedPercent"] == pytest.approx(-25.0)


def test_learned_lines_say_where_each_kind_of_alert_stands():
    runs = (
        [run("confirmed", cls="grafana:oom")] * 8
        + [run("confirmed", cls="grafana:latency")] * 2
        + [run(None, cls="grafana:dns", handoff_reason="tool_error_streak")] * 6
    )
    by_class = {line["incidentClass"]: line for line in report.learned(runs)}
    assert by_class["grafana:oom"]["status"] == report.STATUS_SOLO
    assert by_class["grafana:latency"]["status"] == report.STATUS_REVIEWED
    assert by_class["grafana:dns"]["status"] == report.STATUS_OFF
    assert by_class["grafana:oom"]["held"] == 8
    assert by_class["grafana:oom"]["scoredRuns"] == 8
    assert by_class["grafana:oom"]["saved"] == pytest.approx(6.4)
    # With solo runs turned off for the org, nothing is reported as concluding alone.
    assert {line["status"] for line in report.learned(runs, allow_solo=False)} == {
        report.STATUS_REVIEWED, report.STATUS_OFF,
    }


def test_learned_status_follows_the_planner_for_critical_alerts_and_recent_failures():
    critical = [run("confirmed", cls="grafana:db-down", severity="critical")] * 12
    failed_last = [run("overturned", cls="grafana:oom")] + [run("confirmed", cls="grafana:oom")] * 29
    lines = report.learned(critical + failed_last, strong_severities=("critical",))
    assert {line["incidentClass"]: line["status"] for line in lines} == {
        "grafana:db-down": report.STATUS_REVIEWED,
        "grafana:oom": report.STATUS_REVIEWED,
    }


SONNET = "anthropic/claude-sonnet-5"
PRICES = {HAIKU: 1.0, SONNET: 3.0, OPUS: 5.0}


@pytest.fixture
def routes(monkeypatch):
    pytest.importorskip("flask")
    from routes import model_routing_routes as module

    monkeypatch.setattr(module, "_configured_model", lambda: OPUS)
    monkeypatch.setattr(module, "_input_price", PRICES.get)
    monkeypatch.delenv("MODEL_ROUTING_STRONG_MODEL", raising=False)
    return module


@pytest.fixture
def validate(routes):
    return lambda body: routes.validate_settings(body, [OPUS, HAIKU])


def test_org_cannot_pick_a_strong_model_dearer_than_the_operators(routes, monkeypatch):
    offered = [HAIKU, SONNET, OPUS, "vendor/unpriced"]
    monkeypatch.setattr(routes, "_configured_model", lambda: SONNET)
    assert routes.org_strong_models(offered) == [HAIKU, SONNET]
    clean, error = routes.validate_settings({"strongModel": OPUS}, offered)
    assert clean is None
    assert "operator" in error
    # The operator naming the larger model makes it available to the org.
    monkeypatch.setenv("MODEL_ROUTING_STRONG_MODEL", OPUS)
    assert routes.validate_settings({"strongModel": OPUS}, offered) == ({"strongModel": OPUS}, None)


@pytest.mark.parametrize(
    "body",
    [
        {"strongModel": "anthropic/claude-fable-5.1"},          # not offered by this install
        {"cheapModels": [HAIKU, "openai/gpt-5.6-luna"]},        # one of them not offered
        {"cheapModels": HAIKU},                                  # not a list
        {"enabled": "yes"},
        {"auditRate": 0},                                        # would stop all review of solo runs
        {"auditRate": True},
        {"strongConclusionSeverities": ["sev0"]},
        {"locked": False},                                       # only the operator sets this
        {"maxGatherSteps": 100000},
        ["enabled"],
    ],
)
def test_settings_an_org_may_not_save(validate, body):
    clean, error = validate(body)
    assert clean is None
    assert error


def test_settings_an_org_may_save(validate):
    clean, error = validate({
        "enabled": True, "strongModel": OPUS, "cheapModels": [HAIKU],
        "strongConclusionSeverities": ["critical", "high"], "allowCheapSolo": False, "auditRate": 0.25,
    })
    assert error is None
    assert clean == {
        "enabled": True, "strongModel": OPUS, "cheapModels": [HAIKU],
        "strongConclusionSeverities": ["critical", "high"], "allowCheapSolo": False, "auditRate": 0.25,
    }


def test_locked_install_ignores_org_settings(monkeypatch):
    from chat.backend.agent.routing import config

    monkeypatch.setenv("MODEL_ROUTING", "false")
    monkeypatch.setenv("MODEL_ROUTING_LOCKED", "true")
    monkeypatch.setattr(
        "utils.auth.stateless_auth.get_org_preference", lambda org_id, key: {"enabled": True}, raising=False
    )
    assert config.load_settings("org-1").enabled is False
    monkeypatch.setenv("MODEL_ROUTING_LOCKED", "false")
    assert config.load_settings("org-1").enabled is True
