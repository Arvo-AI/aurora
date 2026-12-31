"""What a person can do in Aurora is listed from Flask's routes, cut to their role and their token."""

from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
from utils.web import operations  # noqa: E402


def create_invitation(data):
    """Invite someone by email."""
    return data.get("email"), data["role"]


def disconnect():
    """Remove the Datadog connection."""


def remove_member(target_user_id):
    """Remove a user from this org (admin only)."""


def request_check():
    """Ask Aurora for a monitor in one sentence."""


def login():
    """No permission named."""


create_invitation.aurora_permission = ("users", "manage")
remove_member.aurora_permission = ("users", "manage")
request_check.aurora_permission = ("connectors", "read")
disconnect.aurora_permission = ("connectors", "write")


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(operations, "get_org_id_from_request", lambda: "org")
    monkeypatch.setattr(operations, "request", SimpleNamespace(headers={"X-Aurora-Client": "mcp"}))
    monkeypatch.setattr(operations, "enforce_with_reload", lambda user, _org, resource, _action: user == "admin" or resource == "connectors")
    monkeypatch.setattr(operations, "checks_enabled", lambda: False)
    rules = [("invite", "/api/orgs/invitations", {"POST", "OPTIONS"}), ("off", "/datadog/disconnect", {"DELETE", "OPTIONS"}),
             ("member", "/api/orgs/members/<target_user_id>", {"DELETE"}), ("check", "/api/detection/checks/request", {"POST"}),
             ("login", "/api/auth/login", {"POST"})]
    return SimpleNamespace(
        url_map=SimpleNamespace(iter_rules=lambda: [SimpleNamespace(endpoint=e, rule=r, methods=m) for e, r, m in rules]),
        view_functions={"invite": create_invitation, "off": disconnect, "login": login, "member": remove_member,
                        "check": request_check})


def test_an_admin_finds_the_operation_and_the_fields_it_takes(app):
    found = operations.find_operations(app, "admin", "invite a member", 10)
    assert found[0] == {"name": "POST /api/orgs/invitations", "what": "create invitation. Invite someone by email.",
                      "query": [], "body": ["email", "role"],
                      "not_here": "Done only in Aurora's web app, by an admin: Settings, Organization, Members."}


def test_an_editor_is_not_shown_it_and_nobody_is_shown_a_route_with_no_permission(app):
    assert [op["name"] for op in operations.find_operations(app, "editor", "", 10)] == ["DELETE /datadog/disconnect"]


def test_what_only_the_web_app_does_is_found_and_says_where(app):
    [first, *_] = operations.find_operations(app, "admin", "remove a member", 10)
    assert first["name"].startswith("DELETE /api/orgs/members/") and "Settings, Organization, Members" in first["not_here"]
    assert operations.mcp_access.route_refusal(remove_member, "DELETE", "/api/orgs/members/<target_user_id>", {}) == first["not_here"]


def test_a_monitoring_that_is_off_is_not_offered(app, monkeypatch):
    for on in (False, True):
        monkeypatch.setattr(operations, "checks_enabled", lambda on=on: on)
        assert ("POST /api/detection/checks/request" in [op["name"] for op in operations.find_operations(app, "admin", "", 10)]) is on


def test_a_question_says_in_words_what_a_route_does():
    assert operations.in_words(create_invitation, "/api/orgs/invitations") == "Create invitation"
    for named, method, rule, said in (
            ("device_detail", "DELETE", "/tailscale_api/devices/<id>", "Delete device (tailscale)"),
            ("cloudflare_zones_post", "POST", "/cloudflare_api/zones", "Save Cloudflare zones"),
            ("github_disconnect", "POST", "/github/disconnect", "Disconnect GitHub"),
            ("save_scaleway_ssh_keys", "DELETE", "/scaleway_api/ssh-keys", "Delete Scaleway SSH keys"),
            ("update_org", "PATCH", "/api/orgs", "Update organization")):
        assert operations.in_words(type("View", (), {"__name__": named})(), rule, method) == said
    assert operations.in_words(disconnect, "/datadog/disconnect") == "Remove the Datadog connection"
