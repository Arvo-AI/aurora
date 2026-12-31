"""Connector limits for calls that arrive through an MCP token.

An MCP token acts as its owner. In chat and in Slack a connector the owner's
role or team has no grant for looks disconnected. The MCP tools reach the same
connectors through their HTTP routes, so the same rule is applied here, once,
before the route runs.
"""

from __future__ import annotations

import logging
import re

from utils.auth import ROLE_VIEWER
from utils.auth.connector_access import (
    Access,
    GrantLoadError,
    access_for,
    denial_message,
    load_grants,
    load_team_rules,
)
from utils.auth.enforcer import ACCESS_CAP_HEADER, ACCESS_CAP_READ_ONLY

logger = logging.getLogger(__name__)

# Set by the MCP proxy on every call it forwards.
MCP_CLIENT_HEADER = "X-Aurora-Client"
MCP_CLIENT = "mcp"
TEXT_CLIENT = "text"  # Aurora's agent, for a person who is texting it
HTTP_CLIENT = "api"  # the same token over plain HTTP: curl, a script, the CLI

# First path segment of a connector's routes -> its id in org_connector_access.
_PATH_CONNECTORS = {
    name: name
    for name in (
        "bitbucket", "cloudbees", "confluence", "coroot", "datadog", "dynatrace",
        "elastic", "github", "gitlab", "grafana", "incidentio", "jenkins", "jira",
        "netdata", "newrelic", "notion", "opsgenie", "pagerduty", "rabbitmq", "redis",
        "sentry", "servicenow", "sharepoint", "spinnaker", "splunk", "sqlserver", "thousandeyes",
        "bigpanda", "gcpmonitoring", "ocimonitoring", "vercel",
        "slack", "teams", "aws", "azure", "cloudflare",
    )
}
_PATH_CONNECTORS.update({
    "tailscale_api": "tailscale", "flyio_api": "flyio", "cloudflare_api": "cloudflare", "oci_api": "oci",
    "ovh_api": "ovh", "scaleway_api": "scaleway", "google-chat": "google_chat", "atlassian": "jira", "gcp": "gcp",
    "api/onboarding": "aws", "api/azure-subscriptions": "azure",
    "api/gcp": "gcp", "auth": "gcp", "login": "gcp", "billing": "gcp", "get-credentials": "aws", "api/kubectl": "kubectl", "api/kubeconfig": "kubectl",
})

# Who is in the organization and as what, a way in which outlives the token, how everyone signs in,
# and what Aurora may run unasked.
_WEB_ONLY = re.compile(r"DELETE /api/(orgs/members|admin/users)/<[^/]+>$|POST /api/(orgs/members|admin/users|laptops)$"
                       r"|POST /api/(rca-phones/(add|<[^/]+>/code)|kubectl/tokens)$"
                       r"|(POST|PATCH) /api/mcp/tokens|(POST|PUT|DELETE) /api/orgs/sso"
                       r"|POST /api/orgs/invitations|(POST|DELETE) /api/admin/users/<[^/]+>/roles"
                       r"|(POST|PUT|DELETE) /api/org/(command-polic(?!ies/test$)|tool-permissions)")
# Steps that take or answer with a secret. Over MCP it would pass through a model and its logs.
_HOLDS_A_SECRET = re.compile(
    r"POST \S*/(connect|connect-platform|connect/bulk|login|auth|kubeconfig/upload|controllers|tokens|access-token|oauth2/refresh)$"
    r"|(POST|PATCH) /(pagerduty|mcp/servers|slack/|teams/|google-chat/|get-credentials)$"
    r"|(GET|POST|PUT) \S*/(webhook-url|webhook-secret|ssh-keys|auth-keys|change-gating)\b"
    r"|POST (/mcp/servers/(entra/|oauth/complete)|/notion/oauth/callback|/github/app/(claim-pending|link-pending)|/api/rca-emails/verify)"
    r"|GET /api/rca-phones$"
)
_STARTS_A_CHAT = re.compile(r"POST /(chat_api/sessions/<[^/]+>/messages|api/incidents/<[^/]+>/chat)$")
# Reads sent as a POST.
READING_POST = re.compile(r"/(search|jobs|query|esql|fetch|parse|fetch-page|fetch-document|validate|preview)$")

_POSTMORTEM_EXPORT = re.compile(r"api/incidents/[^/]+/postmortem/export/[^/]+")


def only_in_web(method: str, rule: str) -> str | None:
    """Where a person does what no token and no text may do, or None when it is not such a step."""
    if not _WEB_ONLY.match(f"{method} {rule}"):
        return None
    page = "Organization, Members" if re.search("members|users|invitations", rule) else "Security" if rule.startswith("/api/org/") else ""
    return "Done only in Aurora's web app" + (", by an admin: Settings, %s." % page if page else ", signed in.")


def is_mcp_call(headers) -> bool:
    return headers.get(MCP_CLIENT_HEADER) in (MCP_CLIENT, HTTP_CLIENT, TEXT_CLIENT)


def route_refusal(view, method: str, rule: str, headers) -> str | None:
    """Why a token may not call this route, or None. Its owner's role is checked by the route itself.

    A route is reachable because it names the permission it needs; one that names none is not.
    """
    permission = getattr(view, "aurora_permission", None)
    reads = method in ("GET", "HEAD")
    if reads and rule == "/health/":
        return None
    if where := only_in_web(method, rule):
        return where
    if permission is None or not (permission[0] or reads):
        return "Aurora allows this only from its web app, signed in."
    if headers.get(MCP_CLIENT_HEADER) == TEXT_CLIENT and _STARTS_A_CHAT.match(f"{method} {rule}"):
        return "Answer here instead: another chat would act without this person's YES."
    if rule.endswith("/stream"):
        return "This is a live feed for the web app. Read the item itself."
    if is_read_only(headers) and not reads and not (permission[1] == "read" and READING_POST.search(rule)):
        return "A read-only token cannot make changes."
    if headers.get(MCP_CLIENT_HEADER) != HTTP_CLIENT and _HOLDS_A_SECRET.match(f"{method} {rule}"):
        return "This step handles a secret, so it is not done through an AI model. Use the web app, the HTTP API or the CLI."
    return None


def is_read_only(headers) -> bool:
    return headers.get(ACCESS_CAP_HEADER) == ACCESS_CAP_READ_ONLY


def connector_for_path(path: str) -> str | None:
    segments = (path or "").strip("/").lower().split("/")
    # A postmortem export writes to the connector named last in its path.
    if _POSTMORTEM_EXPORT.fullmatch("/".join(segments)):
        return _PATH_CONNECTORS.get(segments[-1])
    if segments[0] == "workspaces" and segments[2:3] == ["aws"]:
        return "aws"
    return _PATH_CONNECTORS.get(segments[0]) or _PATH_CONNECTORS.get("/".join(segments[:2]))


class _ViewerCapped(Access):
    """The owner's access, narrowed to what a viewer on the same teams may use.

    A read-only token never reaches a connector, scope or credential that its
    owner's full token cannot, so each answer is the overlap of the two.
    """

    def __init__(self, owner: Access, viewer: Access):
        super().__init__(
            viewer.grants, viewer.roles, viewer.team_rules, viewer.team_ids,
            unavailable=owner.unavailable or viewer.unavailable,
        )
        self._owner = owner

    def credentials(self, connector: str, scope_id: str = ""):
        as_viewer = super().credentials(connector, scope_id)
        as_owner = self._owner.credentials(connector, scope_id)
        if as_viewer is None:
            return as_owner
        if as_owner is None:
            return as_viewer
        return as_viewer & as_owner


def caller_access(user_id: str, read_only: bool) -> Access:
    """The owner's access. A read-only token is also held to the viewer role."""
    owner = access_for(user_id)
    if not read_only:
        return owner
    try:
        grants = load_grants(user_id)
        team_ids, team_rules = load_team_rules(user_id)
    except GrantLoadError:
        # Empty grants mean unlimited. A failed read has to deny instead.
        return Access([], [], unavailable=True)
    return _ViewerCapped(owner, Access(grants, [ROLE_VIEWER], team_rules, team_ids))


def denial_for(user_id: str, path: str, read_only: bool) -> str | None:
    """Why this MCP call may not reach the connector behind ``path``, or None."""
    connector = connector_for_path(path)
    if connector is None:
        return None
    access = caller_access(user_id, read_only)
    if access.may_use(connector):
        return None
    return denial_message(connector, access.checked_as())


def hide_restricted(user_id: str, connectors: dict, read_only: bool) -> dict:
    """Report a connector this caller may not use as not connected.

    The MCP proxy shows a connector's tools only when it is connected, so the
    tools for a limited connector disappear from the client's list.
    """
    access = caller_access(user_id, read_only)
    shown = {}
    for provider, info in connectors.items():
        if isinstance(info, dict) and info.get("connected") and not access.may_use(str(provider).lower()):
            info = {**info, "connected": False}
        shown[provider] = info
    return shown
