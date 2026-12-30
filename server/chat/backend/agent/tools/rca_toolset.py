"""The tool list of an alert investigation.

Tool schemas are sent on every model turn. An investigation is bound the same
tools as a chat, and some of those only report on Aurora itself: how fast
incidents are resolved, what the models cost, what Actions exist, what other
chats said. No investigation step uses them.
"""

from __future__ import annotations

from typing import Any, List

# Reporting on Aurora, not on the customer's systems. Tools that read incidents,
# alerts, services, findings and postmortems stay: an investigation uses them.
REPORTING_TOOLS = frozenset({
    "get_metrics_summary",
    "get_mttr",
    "get_incident_frequency",
    "get_change_failure_rate",
    "get_llm_usage_summary",
    "list_actions",
    "list_action_runs",
    "get_action",
    "search_conversations",
    "search_tool_calls",
    "get_conversation",
})


def investigation_tools(tools: List[Any]) -> List[Any]:
    """``tools`` without the reporting tools, in name order.

    The order is fixed so that the cached prefix of the request (tools come
    first in it) is the same from one investigation to the next.
    """
    kept = [t for t in tools if getattr(t, "name", None) not in REPORTING_TOOLS]
    return sorted(kept, key=lambda t: str(getattr(t, "name", "")))
