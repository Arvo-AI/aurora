"""MONITORING_VERSION picks which Monitoring an install runs: actions, legacy or off.

Both versions' code stays in place. What a version turns on, and what it leaves
alone, is what these cases pin down.
"""
import importlib
from unittest.mock import MagicMock

import pytest

from services import detection

LEGACY_KEYS = {"detection_check_review", "monitoring_coverage_scan"}


@pytest.mark.parametrize("value, version", [
    (None, "actions"), ("", "actions"), ("actions", "actions"), (" Legacy ", "legacy"),
    ("off", "off"), ("anything else", "actions"),
])
def test_the_version_is_read_from_the_setting_and_is_actions_unless_it_says_otherwise(monkeypatch, value, version):
    if value is None:
        monkeypatch.delenv("MONITORING_VERSION", raising=False)
    else:
        monkeypatch.setenv("MONITORING_VERSION", value)
    assert detection.monitoring_version() == version


# version, DETECTION_CHECKS_ENABLED -> checks run, there is a Monitoring page, chat may be read
@pytest.mark.parametrize("version, checks_switch, expected", [
    ("actions", None, (False, True, True)),
    ("legacy", None, (True, True, True)),
    ("off", None, (False, False, True)),
    # The switch of the legacy checks: off with them on legacy, and nothing to any other version.
    ("legacy", "false", (False, False, False)),
    ("actions", "false", (False, True, True)),
    ("off", "false", (False, False, True)),
])
def test_what_each_version_turns_on(monkeypatch, version, checks_switch, expected):
    monkeypatch.setenv("MONITORING_VERSION", version)
    monkeypatch.delenv("DETECTION_CHAT_INTAKE_ENABLED", raising=False)
    if checks_switch is None:
        monkeypatch.delenv("DETECTION_CHECKS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("DETECTION_CHECKS_ENABLED", checks_switch)
    assert (detection.checks_enabled(), detection.monitoring_enabled(), detection.chat_intake_enabled()) == expected


@pytest.mark.parametrize("version", ["actions", "legacy", "off"])
def test_reading_chat_has_its_own_switch_on_every_version(monkeypatch, version):
    monkeypatch.setenv("MONITORING_VERSION", version)
    monkeypatch.setenv("DETECTION_CHAT_INTAKE_ENABLED", "false")
    assert detection.chat_intake_enabled() is False


@pytest.mark.parametrize("version, enabled", [("actions", True), ("legacy", True), ("off", False)])
def test_the_status_route_says_which_version_and_whether_there_is_a_page(monkeypatch, version, enabled):
    from flask import Flask

    import routes.detection.detection_routes as routes

    monkeypatch.setenv("MONITORING_VERSION", version)
    monkeypatch.delenv("DETECTION_CHECKS_ENABLED", raising=False)
    with Flask(__name__).test_request_context("/api/detection/status"):
        answer = routes.get_status.__wrapped__("user-1").get_json()
    assert answer == {"enabled": enabled, "version": version}


@pytest.mark.parametrize("version, counts", [("actions", True), ("legacy", False), ("off", False)])
def test_the_monitor_mark_counts_only_where_monitors_are_actions(monkeypatch, version, counts):
    from routes.actions import actions_routes
    from services.actions import monitor_verdict

    monkeypatch.setenv("MONITORING_VERSION", version)
    assert monitor_verdict.marked_monitor({"monitor": True}) is True
    assert monitor_verdict.is_monitor({"monitor": True}) is counts
    assert monitor_verdict.is_monitor({"interval_seconds": 600}) is False
    # A schedule saved on another version does not carry the mark.
    kept = actions_routes._schedule_config({"monitor": True, "interval_seconds": 600}, 600)
    assert kept == ({"interval_seconds": 600, "monitor": True} if counts else {"interval_seconds": 600})


@pytest.mark.parametrize("version, system_key, marked_monitor, runs", [
    # A monitor runs only where monitors are Actions.
    ("actions", None, True, True), ("legacy", None, True, False), ("off", None, True, False),
    # An ordinary scheduled Action runs everywhere.
    ("actions", None, False, True), ("legacy", None, False, True), ("off", None, False, True),
    ("off", "hpa_vpa_rightsizing", False, True),
    # Legacy Monitoring's own built-ins run on legacy only: elsewhere their tools are withheld.
    ("legacy", "monitoring_coverage_scan", False, True),
    ("actions", "monitoring_coverage_scan", False, False),
    ("off", "monitoring_coverage_scan", False, False),
    ("legacy", "detection_check_review", False, True),
    ("actions", "detection_check_review", False, False),
    ("off", "detection_check_review", False, False),
])
def test_which_scheduled_actions_a_version_lets_run(version, system_key, marked_monitor, runs):
    from services.actions import scheduler

    assert scheduler._version_runs(version, system_key, marked_monitor) is runs


def test_the_legacy_built_ins_are_seeded_on_legacy_monitoring_only(monkeypatch):
    from services.actions import system_actions

    def keys():
        return {a["system_key"] for a in system_actions.SYSTEM_ACTIONS}

    try:
        for version in ("actions", "off"):
            monkeypatch.setenv("MONITORING_VERSION", version)
            importlib.reload(system_actions)
            assert not LEGACY_KEYS & keys()
            assert "generate_postmortem" in keys()
        monkeypatch.setenv("MONITORING_VERSION", "legacy")
        importlib.reload(system_actions)
        assert LEGACY_KEYS <= keys()
    finally:
        # The list is built at import: leave it as the rest of the suite found it.
        monkeypatch.undo()
        importlib.reload(system_actions)


def test_a_look_is_told_about_checks_on_legacy_monitoring_only(monkeypatch):
    from services.detection.chat_intake import verification_prompt

    report = {"id": "r1", "claim": "checkout is slow", "asset": "checkout"}
    checks = [{"name": "checkout replicas", "last_status": "fail", "last_observed": "0", "prediction": "p"}]

    monkeypatch.setenv("MONITORING_VERSION", "legacy")
    assert "checkout replicas: fail (last value: 0)" in verification_prompt(report, checks)

    monkeypatch.setenv("MONITORING_VERSION", "actions")
    prompt = verification_prompt(report, [])
    assert "Aurora's own checks" not in prompt
    # No line is left where the checks would have been.
    assert "The asset it seems to be about: checkout\nHow to go about it:" in prompt
    assert 'report_id "r1"' in prompt


def test_the_assets_offered_include_watched_ones_on_legacy_monitoring_only(monkeypatch):
    from services.detection import chat_signals

    cursor = MagicMock()
    cursor.fetchall.return_value = [("checkout",), ("Checkout ",), ("api",)]

    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert chat_signals.known_assets(cursor, "org-1") == ["checkout", "api"]
    assert "detection_checks" not in cursor.execute.call_args[0][0]

    monkeypatch.setenv("MONITORING_VERSION", "legacy")
    assert chat_signals.known_assets(cursor, "org-1") == ["checkout", "api"]
    assert "detection_checks" in cursor.execute.call_args[0][0]
