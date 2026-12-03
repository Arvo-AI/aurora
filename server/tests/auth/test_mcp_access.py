"""Connector limits from the Access tab apply to calls made with an MCP token."""

import pytest
from utils.auth import connector_access, mcp_access
from utils.auth.connector_access import Grant, GrantLoadError

OWNER = "u-owner"


@pytest.fixture
def org(monkeypatch):
    """An org's saved limits and the token owner's role and teams."""
    state = {"grants": [], "team_rules": [], "team_ids": [], "roles": ["editor"]}
    monkeypatch.setattr(connector_access, "load_grants", lambda _uid: state["grants"])
    monkeypatch.setattr(mcp_access, "load_grants", lambda _uid: state["grants"])
    rules = lambda _uid: (state["team_ids"], state["team_rules"])
    monkeypatch.setattr(connector_access, "load_team_rules", rules)
    monkeypatch.setattr(mcp_access, "load_team_rules", rules)
    monkeypatch.setattr(connector_access, "_roles_for", lambda _uid: state["roles"])
    return state


def test_a_connector_limited_to_admins_is_closed_to_an_editors_token(org):
    org["grants"] = [Grant("datadog", "", "", "admin")]

    denial = mcp_access.denial_for(OWNER, "/datadog/logs/search", read_only=False)

    assert "datadog" in denial
    org["roles"] = ["admin"]
    assert mcp_access.denial_for(OWNER, "/datadog/logs/search", read_only=False) is None


def test_only_the_limited_connector_is_closed(org):
    org["grants"] = [Grant("datadog", "", "", "admin")]

    assert mcp_access.denial_for(OWNER, "/splunk/search", read_only=False) is None
    assert mcp_access.denial_for(OWNER, "/api/incidents", read_only=False) is None


def test_a_read_only_token_is_checked_as_a_viewer_not_as_its_owner(org):
    org["roles"] = ["admin"]
    org["grants"] = [Grant("jira", "", "", "admin"), Grant("jira", "", "", "editor")]

    assert mcp_access.denial_for(OWNER, "/jira/search", read_only=False) is None
    assert mcp_access.denial_for(OWNER, "/jira/search", read_only=True) is not None

    org["grants"].append(Grant("jira", "", "", "viewer"))
    assert mcp_access.denial_for(OWNER, "/jira/search", read_only=True) is None


def test_a_read_only_token_never_reaches_what_its_owners_full_token_cannot(org):
    org["roles"] = ["editor"]
    org["grants"] = [Grant("jira", "", "", "viewer")]

    assert mcp_access.denial_for(OWNER, "/jira/search", read_only=False) is not None
    assert mcp_access.denial_for(OWNER, "/jira/search", read_only=True) is not None


def test_a_postmortem_export_is_checked_against_the_connector_it_writes_to(org):
    org["grants"] = [Grant("jira", "", "", "admin")]

    assert mcp_access.denial_for(OWNER, "/api/incidents/42/postmortem/export/jira", read_only=False) is not None
    assert mcp_access.denial_for(OWNER, "/api/incidents/42/postmortem/export/notion", read_only=False) is None
    assert mcp_access.denial_for(OWNER, "/api/incidents/42/postmortem", read_only=False) is None


def test_the_owners_team_rules_replace_the_org_wide_ones(org):
    org["grants"] = [Grant("sentry", "", "", "admin")]
    org["team_ids"] = ["team-db"]
    org["team_rules"] = [Grant("sentry", "", "", "editor", team_id="team-db")]

    assert mcp_access.denial_for(OWNER, "/sentry/issues", read_only=False) is None

    org["team_ids"] = []
    assert mcp_access.denial_for(OWNER, "/sentry/issues", read_only=False) is not None


def test_a_connector_limited_to_nobody_stays_closed(org):
    org["roles"] = ["admin"]
    org["grants"] = [Grant("elastic", "", "", connector_access.RESTRICTED_MARKER)]

    assert mcp_access.denial_for(OWNER, "/elastic/search", read_only=False) is not None


def test_limits_that_cannot_be_read_close_connectors_for_a_read_only_token(org, monkeypatch):
    def _fail(_uid):
        raise GrantLoadError("down")

    monkeypatch.setattr(mcp_access, "load_grants", _fail)

    assert mcp_access.denial_for(OWNER, "/datadog/monitors", read_only=True) is not None


def test_a_limited_connector_is_reported_as_not_connected(org):
    org["grants"] = [Grant("datadog", "", "", "admin")]
    status = {"datadog": {"connected": True}, "splunk": {"connected": True}, "jira": {"connected": False}}

    shown = mcp_access.hide_restricted(OWNER, status, read_only=False)

    assert shown == {
        "datadog": {"connected": False},
        "splunk": {"connected": True},
        "jira": {"connected": False},
    }
