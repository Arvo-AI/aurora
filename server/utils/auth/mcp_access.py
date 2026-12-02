"""Connector limits for calls that arrive through an MCP token.

An MCP token acts as its owner. In chat and in Slack a connector the owner's
role or team has no grant for looks disconnected. The MCP tools reach the same
connectors through their HTTP routes, so the same rule is applied here, once,
before the route runs.
"""

from __future__ import annotations

import logging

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

# First path segment of a connector's routes -> its id in org_connector_access.
_PATH_CONNECTORS = {
    name: name
    for name in (
        "bitbucket", "cloudbees", "confluence", "coroot", "datadog", "dynatrace",
        "elastic", "github", "gitlab", "grafana", "incidentio", "jenkins", "jira",
        "netdata", "newrelic", "notion", "opsgenie", "pagerduty", "rabbitmq",
        "sentry", "servicenow", "sharepoint", "spinnaker", "splunk", "thousandeyes",
        "bigpanda",
    )
}


def is_mcp_call(headers) -> bool:
    return headers.get(MCP_CLIENT_HEADER) == MCP_CLIENT


def is_read_only(headers) -> bool:
    return headers.get(ACCESS_CAP_HEADER) == ACCESS_CAP_READ_ONLY


def connector_for_path(path: str) -> str | None:
    segment = (path or "").lstrip("/").split("/", 1)[0].lower()
    return _PATH_CONNECTORS.get(segment)


def caller_access(user_id: str, read_only: bool) -> Access:
    """The owner's access, or the owner's teams with the viewer role for a read-only token."""
    if not read_only:
        return access_for(user_id)
    try:
        grants = load_grants(user_id)
        team_ids, team_rules = load_team_rules(user_id)
    except GrantLoadError:
        # Empty grants mean unlimited. A failed read has to deny instead.
        return Access([], [], unavailable=True)
    return Access(grants, [ROLE_VIEWER], team_rules, team_ids)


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
