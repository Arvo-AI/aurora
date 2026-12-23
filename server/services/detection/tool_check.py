"""A monitor check that calls one of Aurora's read tools instead of running a command.

Commands reach only clouds and clusters. Most of what a monitor watches is read
through a tool (Datadog, New Relic, Elastic, RabbitMQ, an incident platform), so
a check may also name a tool, its arguments and a JMESPath to the one value it
compares.

READ_TOOLS is an allowlist, so a tool added later is not a check until someone
puts it here. A tool is on it only when every call it can make is a read: a
tool that also writes (cloudflare_action, jira_add_comment) is not, and neither
is one whose query language can write (search_splunk: `| outputlookup`,
`| delete`), nor mcp_call_tool, whose "read-only" is only what the MCP server
says of its own tools. The tool is still taken from the tool set the monitor's own run
gets, in Ask mode, so a connector that is not connected, or not open to the
monitor's owner, has no tool to call.
"""
import json
from typing import Any, Dict, Optional, Tuple

import jmespath

from utils.jmespath_query import QueryFailed, search

READ_TOOLS = frozenset({
    # metrics, logs, traces and alerts
    "query_datadog", "query_newrelic", "query_dynatrace", "query_sentry", "query_opsgenie",
    "query_flyio_metrics", "query_cloudflare", "grafana_list_alerts",
    "elastic_esql", "elastic_search_logs", "elastic_get_alerts", "elastic_get_fields", "elastic_list_indices",
    "coroot_get_incidents", "coroot_get_incident_detail", "coroot_get_applications", "coroot_get_app_detail",
    "coroot_get_app_logs", "coroot_get_overview_logs", "coroot_get_traces", "coroot_query_metrics",
    "coroot_get_nodes", "coroot_get_node_detail", "coroot_get_deployments", "coroot_get_risks",
    "coroot_get_service_map", "coroot_get_costs",
    "rabbitmq_list_brokers", "rabbitmq_get_overview", "rabbitmq_list_nodes", "rabbitmq_list_queues",
    "rabbitmq_get_queue", "rabbitmq_list_connections", "rabbitmq_list_consumers", "rabbitmq_list_exchanges",
    "rabbitmq_list_bindings", "rabbitmq_health_checks",
    "thousandeyes_list_tests", "thousandeyes_get_test_detail", "thousandeyes_get_test_results",
    "thousandeyes_get_alerts", "thousandeyes_get_alert_rules", "thousandeyes_get_agents",
    "thousandeyes_get_endpoint_agents", "thousandeyes_get_bgp_monitors", "thousandeyes_get_dashboards",
    "thousandeyes_get_dashboard_widget", "thousandeyes_get_internet_insights",
    # incidents and tickets
    "list_incidentio_incidents", "get_incidentio_incident", "list_incidentio_alerts", "get_incidentio_alert",
    "get_incidentio_timeline", "list_servicenow_incidents", "get_servicenow_incident",
    "jira_search_issues", "jira_get_issue",
})

# Aurora sets these on every tool call, and a tool takes them as given when passed. No tool's schema has
# them, so a call drops them, but a check must not depend on that: it would run as someone else.
_CONTEXT_ARGS = frozenset({"user_id", "session_id"})
_MAX_ARGS = 4000  # as a command
_MAX_PATH = 300
# Parsed, JSON takes several times its size in this process, the worker. A check reads one value,
# so an answer this large is the tool's arguments asking for too much.
_MAX_ANSWER = 2_000_000


def problem(tool: str, args: Any, path: str) -> str:
    """Why this tool check cannot be saved, or ''. Calls nothing."""
    if tool not in READ_TOOLS:
        return "%s cannot be a check. A check calls one of: %s" % (tool, ", ".join(sorted(READ_TOOLS)))
    if not isinstance(args, dict):
        return "args must be an object"
    context = _CONTEXT_ARGS & set(args)
    if context:
        return "args must not set %s" % ", ".join(sorted(context))
    try:
        size = len(json.dumps(args))
    except (TypeError, ValueError):
        return "args must be plain JSON"
    if size > _MAX_ARGS:
        return "args must be at most %d characters as JSON" % _MAX_ARGS
    if len(path) > _MAX_PATH:
        return "path must be at most %d characters" % _MAX_PATH
    if path:
        try:
            jmespath.compile(path)
        except (RecursionError, TypeError, ValueError):  # JMESPathError is a ValueError
            return "path is not a JMESPath expression"
    return ""


def _json(text: str) -> Any:
    """*text* parsed as JSON, or None when it is not."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def _error_of(answer: Any) -> Optional[str]:
    """What a tool said went wrong, when its answer is the error shape the tools use."""
    if isinstance(answer, dict) and answer.get("error") and not answer.get("success"):
        error = answer.get("message") if answer.get("error") is True else answer.get("error")
        return str(error or "the tool failed")
    return None


def reading(raw: Any, path: str) -> Tuple[str, str]:
    """(what the assertion is checked against, '') or ('', why the answer cannot be read).

    With a path, the tool's JSON answer is searched with it: a list it selects
    becomes one line per item, so `lines` counts the items.
    """
    if not isinstance(raw, str):
        raw = json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw or "")
    if len(raw) > _MAX_ANSWER:
        return "", "the tool's answer is over %d characters: narrow its args" % _MAX_ANSWER
    answer = _json(raw)
    error = _error_of(answer)
    if error:
        return "", error
    if not path:
        return raw, ""
    if answer is None:
        return "", "the tool's answer is not JSON, so path cannot be applied"
    try:
        found = search(path, True, answer)
    except QueryFailed as failed:
        return "", "path could not be applied: %s" % failed
    value = _json(found)  # not JSON: a string, printed bare
    if isinstance(value, list):
        return "\n".join(item if isinstance(item, str) else json.dumps(item) for item in value), ""
    return found.strip(), ""


def describe(check: Dict[str, Any]) -> str:
    """The check as one line: what it calls, with what, and the value it reads."""
    shown = "%s %s" % (check["tool"], json.dumps(check.get("args") or {}, sort_keys=True))
    return shown + (" | path %s" % check["path"] if check.get("path") else "")
