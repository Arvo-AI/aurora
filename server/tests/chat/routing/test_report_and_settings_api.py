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


def test_summary_adds_up_cost_and_verdicts():
    runs = [
        run("confirmed"), run("confirmed"), run("refined"), run("overturned"),
        run(None, handoff_reason="repeated_tool_call", actual=1.10, baseline=1.00),
        run(None, concluded_by="cheap", plan_mode="cheap_solo", actual=0.03, baseline=1.00),
        # An unrouted run costs what it costs and saves nothing.
        run(None, cheap_model=None, plan_mode="strong_only", actual=1.00, baseline=1.00),
    ]
    summary = report.summarize(runs)
    assert summary["runs"] == 7 and summary["routedRuns"] == 6
    assert summary["actualCost"] == pytest.approx(0.8 + 1.10 + 0.03 + 1.00)
    assert summary["saved"] == pytest.approx(7.00 - 2.93)
    assert (summary["confirmedDrafts"], summary["refinedDrafts"], summary["overturnedDrafts"]) == (2, 1, 1)
    assert summary["reviewedDrafts"] == 4
    assert summary["soloRuns"] == 1 and summary["rescues"] == 1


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
    assert by_class["grafana:oom"]["held"] == 8 and by_class["grafana:oom"]["scoredRuns"] == 8
    assert by_class["grafana:oom"]["saved"] == pytest.approx(6.4)
    # With solo runs turned off for the org, nothing is reported as concluding alone.
    assert {line["status"] for line in report.learned(runs, allow_solo=False)} == {
        report.STATUS_REVIEWED, report.STATUS_OFF,
    }


@pytest.fixture
def validate(monkeypatch):
    pytest.importorskip("flask")
    from routes import model_routing_routes as routes

    return lambda body: routes.validate_settings(body, [OPUS, HAIKU])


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
    assert clean is None and error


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
