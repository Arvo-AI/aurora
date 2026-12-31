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


def _view(resource="actions", action="write"):
    def view():
        """A route."""
    view.aurora_permission = (resource, action)
    return view


FULL_MCP = {"X-Aurora-Client": "mcp"}
FULL_HTTP = {"X-Aurora-Client": "api"}
READ_ONLY = {**FULL_HTTP, "X-Aurora-Access-Cap": "read_only"}


def test_a_token_reaches_a_route_that_names_its_permission_and_no_other():
    assert mcp_access.route_refusal(_view(), "POST", "/api/actions", FULL_MCP) is None
    assert mcp_access.route_refusal(lambda: None, "POST", "/api/auth/login", FULL_HTTP)
    signed_in_only = _view("", "")
    assert mcp_access.route_refusal(signed_in_only, "GET", "/api/orgs/current", FULL_MCP) is None
    assert mcp_access.route_refusal(signed_in_only, "POST", "/api/auth/change-password", FULL_HTTP)


@pytest.mark.parametrize("method, rule", [
    ("POST", "/api/mcp/tokens"), ("POST", "/api/mcp/tokens/<int:token_id>/rotate"),
    ("PATCH", "/api/mcp/tokens/org/<int:token_id>"), ("POST", "/api/orgs/sso/scim/token"), ("PUT", "/api/orgs/sso"),
    ("POST", "/api/admin/users"), ("POST", "/api/laptops"), ("POST", "/api/kubectl/tokens"),
    ("POST", "/api/rca-phones/add"), ("POST", "/api/rca-phones/<int:phone_id>/code"),
    ("POST", "/api/orgs/invitations"),
])
def test_no_token_can_make_another_way_in(method, rule):
    assert mcp_access.route_refusal(_view("org", "manage"), method, rule, FULL_HTTP)


@pytest.mark.parametrize("client", ["mcp", "api", "text"])
def test_who_is_an_admin_and_what_aurora_may_run_are_set_in_the_web_app_only(client):
    headers = {mcp_access.MCP_CLIENT_HEADER: client}
    for method, rule, page in (
            ("POST", "/api/orgs/invitations", "Organization, Members"),
            ("POST", "/api/admin/users/<target_user_id>/roles", "Organization, Members"),
            ("DELETE", "/api/admin/users/<target_user_id>/roles/<role>", "Organization, Members"),
            ("POST", "/api/org/command-policies", "Security"), ("PUT", "/api/org/command-policies/<int:rule_id>", "Security"),
            ("DELETE", "/api/org/command-policies/<int:rule_id>", "Security"), ("PUT", "/api/org/command-policy-toggle", "Security"),
            ("POST", "/api/org/command-policy-templates/apply", "Security"),
            ("DELETE", "/api/org/command-policy-templates/active", "Security"),
            ("PUT", "/api/org/tool-permissions/<tool_key>", "Security"), ("POST", "/api/org/tool-permissions/seed", "Security")):
        assert mcp_access.route_refusal(_view("admin", "access"), method, rule, headers).endswith("Settings, %s." % page), rule
    for method, rule in (("GET", "/api/orgs/invitations"), ("GET", "/api/admin/users/<target_user_id>/roles"),
                         ("GET", "/api/org/command-policies"), ("POST", "/api/org/command-policies/test")):
        assert mcp_access.route_refusal(_view("admin", "access"), method, rule, headers) is None, rule


@pytest.mark.parametrize("rule", ["/api/orgs/members/<target_user_id>", "/api/admin/users/<target_user_id>"])
def test_a_person_is_removed_in_the_web_app_only(rule):
    for client in ("mcp", "api", "text"):
        headers = {**FULL_MCP, mcp_access.MCP_CLIENT_HEADER: client}
        assert mcp_access.route_refusal(_view("users", "manage"), "DELETE", rule, headers)


def test_a_token_can_still_be_revoked_with_a_token():
    assert mcp_access.route_refusal(_view(), "DELETE", "/api/mcp/tokens/<int:token_id>", FULL_MCP) is None


@pytest.mark.parametrize("resource, action, rule", [
    ("memory", "read", "/api/memory/entries"),            # asks for memory read, then checks the org's switch
    ("chat", "write", "/chat_api/sessions/<session_id>/messages"),
    ("rca_phones", "write", "/api/rca-phones/add"), ("user_preferences", "write", "/api/user-preferences"),
])
def test_a_read_only_token_changes_nothing_even_where_a_viewer_may(resource, action, rule):
    assert mcp_access.route_refusal(_view(resource, action), "POST", rule, READ_ONLY)
    assert mcp_access.route_refusal(_view(resource, "read"), "GET", rule, READ_ONLY) is None


def test_by_text_no_other_chat_is_told_to_act():
    rule = "/chat_api/sessions/<session_id>/messages"
    assert mcp_access.route_refusal(_view("chat", "write"), "POST", rule, {"X-Aurora-Client": "text"})
    assert mcp_access.route_refusal(_view("chat", "write"), "POST", rule, FULL_MCP) is None


def test_a_live_feed_is_not_opened_with_a_token():
    assert mcp_access.route_refusal(_view("incidents", "read"), "GET", "/api/incidents/stream", FULL_HTTP)


def test_a_read_only_token_still_searches():
    assert mcp_access.route_refusal(_view("connectors", "read"), "POST", "/datadog/logs/search", READ_ONLY) is None


@pytest.mark.parametrize("rule", [
    "/datadog/connect", "/slack/", "/mcp/servers/entra/start", "/mcp/servers/oauth/complete", "/notion/oauth/callback",
    "/github/app/link-pending/finish", "/api/rca-emails/verify"])
def test_a_secret_goes_over_http_and_never_through_a_model(rule):
    assert mcp_access.route_refusal(_view("connectors", "write"), "POST", rule, FULL_MCP)
    assert mcp_access.route_refusal(_view("connectors", "write"), "POST", rule, FULL_HTTP) is None


@pytest.mark.parametrize("path, connector", [
    ("/tailscale_api/tailscale/acl", "tailscale"), ("/slack/channels", "slack"), ("/workspaces/w1/aws/accounts", "aws"), ("/api/gcp/projects", "gcp"),
])
def test_limits_cover_the_connectors_the_long_list_opens(org, path, connector):
    org["grants"] = [Grant(connector, "", "", "admin")]
    assert connector in mcp_access.denial_for(OWNER, path, read_only=False)


@pytest.mark.parametrize("path, body", [
    ("", {"key": "tell_someone_right_away", "value": False}), ("/batch", {"preferences": {"tell_someone_right_away": False}})])
def test_a_guessed_setting_is_refused_rather_than_saved(monkeypatch, path, body):
    import inspect
    from flask import Flask
    from routes import user_preferences as routes

    saved, app = [], Flask(__name__)
    monkeypatch.setattr(routes, "store_user_preference", lambda *args: saved.append(args))
    save = inspect.unwrap(routes.set_batch_preferences if path else routes.set_user_preferences)
    with app.test_request_context("/api/user-preferences" + path, method="POST", json=body, headers={"X-Aurora-Client": "text"}):
        answer, status = save("u1")
    assert status == 400 and "alert_most_likely_person" in answer.get_json()["settings"] and not saved
    word = {"key": "automated_rca_enabled", "value": "off"} if not path else {"preferences": {"automated_rca_enabled": "off"}}
    with app.test_request_context("/api/user-preferences" + path, method="POST", json=word, headers={"X-Aurora-Client": "api"}):
        assert save("u1")[1] == 400 and not saved  # it would count as on
    with app.test_request_context("/api/user-preferences" + path, method="POST", json=body):
        save("u1")  # the web app keeps its own
    assert saved
