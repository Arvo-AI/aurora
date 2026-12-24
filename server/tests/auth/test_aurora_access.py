"""Runs Aurora starts itself use the Aurora team's connector rules, open by default."""

import pytest

from utils.auth import connector_access as ca
from utils.auth.connector_access import Grant

ALERT = {"source": "grafana"}
ASKED = {"source": "slack"}


@pytest.fixture
def rules(monkeypatch):
    """Rules saved for Aurora. The account's own access is limited to nothing."""
    saved = []
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: saved if team == "aurora" else [])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [Grant("aws", "", "", ca.RESTRICTED_MARKER)])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr(ca, "_roles_for", lambda _uid: ["viewer"])
    return saved


def test_by_default_aurora_may_use_a_connector_limited_for_everyone(rules):
    assert ca.may_use("u1", "aws") is False
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "aws") is True
        assert ca.credentials_for_user("u1", "aws") is None  # not limited at all
    assert ca.may_use("u1", "aws") is False


def test_an_admins_rule_limits_aurora_and_only_that_connector(rules):
    rules.append(Grant("aws", "", "", ca.RESTRICTED_MARKER, "aurora"))
    rules.append(Grant("gcp", "p1", "read", "admin", "aurora"))
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "aws") is False
        assert ca.credentials_for_user("u1", "gcp", "p1") == frozenset({"read"})
        assert ca.may_use("u1", "gcp", "p2") is False
        assert ca.may_use("u1", "github") is True
        assert ca.denial_text("u1", "aws").startswith(
            "Aurora doesn't have access to aws when it runs by itself. Ask an admin")


@pytest.mark.parametrize("meta", [
    ASKED,
    {"source": "chat_messages_route", "mode": "agent"},
    {"source": "monitor_question", "trigger": "manual"},
    {"source": "prediscovery", "trigger": "new_connector"},
    {"source": "action", "trigger": "new_connector"},
    # Aurora started these, but somebody wrote what they do.
    {"source": "action", "trigger": "schedule"},
    {"source": "action", "trigger": "on_incident"},
    {"source": "monitor_checks"},  # the fixer of a monitor's checks
    {"source": "monitor_question", "trigger": "schedule"},
    {"source": "chat", "by_aurora": True},  # the investigation of an incident one opened
])
def test_a_run_a_person_asked_for_or_wrote_keeps_the_accounts_access(rules, meta):
    with ca.pin_run_access("u1", meta):
        assert ca.may_use("u1", "aws") is False
        assert ca.running_as_aurora() is False


def test_an_investigation_started_inside_auroras_own_run_keeps_auroras_access(rules):
    with ca.pin_run_access("u1", {"source": "chat", "access_as": "aurora"}):
        assert ca.may_use("u1", "aws") is True


def test_a_slack_guest_is_still_a_viewer(rules):
    with ca.pin_run_access("u1", {"source": "slack", "access_as": "general_viewer"}):
        assert ca.pinned_roles() == ["viewer"]
        assert ca.may_use("u1", "aws") is False


def test_a_look_into_something_said_in_a_channel_sees_what_any_member_may(rules):
    from services.detection.chat_intake import _meta
    from utils.run_identity import started_by_aurora

    meta = _meta({"id": "r1"})
    assert started_by_aurora(meta) is True  # the audit log still names Aurora
    with ca.pin_run_access("u1", meta):
        assert ca.pinned_roles() == ["viewer"]
        assert ca.running_as_aurora() is False
        assert ca.may_use("u1", "aws") is False
        assert ca.may_use("u1", "github") is True


def test_a_failed_rule_read_denies(rules, monkeypatch):
    def fail(*_a):
        raise ca.GrantLoadError("down")

    monkeypatch.setattr(ca, "load_team_grants", fail)
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "github") is False


def test_aurora_is_not_taken_for_a_slack_guest(rules):
    """Memory and audit checks keep using the account; the prompt names nobody."""
    with ca.pin_run_access("u1", ALERT):
        assert ca.pinned_roles() is None
        assert ca.describe_caller("u1") == "Aurora started this run by itself. No person is asking."


def test_settings_start_open_and_go_back_to_open():
    from routes.connector_access import _general_grants, _plan_save

    general = _general_grants("u1", "aurora")
    assert general == []
    entry = {"scopes": [{"id": "", "credentials": [{"id": ""}]}]}
    store, rows = _plan_save("aws", entry, general, True, [], "aurora")
    assert store is True
    assert [(g.role, g.team_id) for g in rows] == [(ca.RESTRICTED_MARKER, "aurora")]
    store, _rows = _plan_save("aws", entry, general, False, [], "aurora")
    assert store is False
