import operator
from typing import List, Any, Dict, Optional, Annotated
from langchain_core.messages import AnyMessage
from pydantic import BaseModel, ConfigDict



# Background runs that are given a job to do rather than an incident to explain:
# an Action, and a monitor someone asked for on the Monitoring page. They get the
# full toolkit and every connected integration's skills, as an RCA does, without
# the RCA's own mandates (a root cause, an incident report).
JOB_SOURCES = frozenset({"action", "monitor_request"})

# Background looks that follow the RCA's investigation rules but answer a
# question instead of explaining an alert (services/detection/questions.py).
# They get the connected integrations' skills and one agent, and none of the
# alert mandates: list every provider, find a root cause, give remediation.
QUESTION_SOURCES = frozenset({"monitor_question"})


class State(BaseModel):
    messages: List[AnyMessage] = []
    question: str
    refined_question: Optional[str] = None
    user_id: Optional[str] = None
    session_id: Optional[str] = None  # Add session ID for tracking chat sessions
    incident_id: Optional[str] = None  # Incident ID for RCA sessions
    incident_start_time: Optional[str] = None  # ISO 8601 timestamp from incidents.started_at
    # Recent GCP configuration changes read before the RCA's first turn
    # (chat/background/gcp_change_audit.py). Part of the system prompt whatever skills load.
    config_changes_section: Optional[str] = None
    org_id: Optional[str] = None  # Org ID for tenant-scoped telemetry
    provider_preference: Optional[List[str]] = None  # Must be explicitly set, e.g. ["gcp", "aws", "azure"]
    selected_project_id: Optional[str] = None  # Selected project ID from frontend UI
    attachments: Optional[List[Dict[str, Any]]] = None  # File attachments
    model: Optional[str] = None  # Selected model from frontend
    mode: Optional[str] = None  # Chat mode: 'agent' or 'ask'
    trigger_rca_requested: bool = False  # True when user explicitly clicked "Trigger RCA" button
    trigger_action_id: Optional[str] = None  # Action ID when user triggered /action command
    is_background: bool = (
        False  # True for background chats (webhook-triggered, no user interaction)
    )
    is_postmortem_action: bool = (
        False  # True only when the session is the dedicated "Generate Postmortem" action
    )
    is_hpa_vpa_action: bool = (
        False  # True only when the session is the built-in "Right-Sizing Audit" action
    )
    is_coverage_scan_action: bool = (
        False  # True only when the session is the built-in "Monitoring Coverage Scan" action
    )
    is_monitor_request: bool = (
        False  # True only when a person asked for a monitor from the Monitoring page
    )
    is_pr_review: bool = False  # True for PR change-gating risk reviews
    rca_context: Optional[Dict[str, Any]] = (
        None  # RCA-specific context (source, providers) - used by prompt_builder
    )
    trigger_source: Optional[str] = (
        None  # Background trigger source (trigger_metadata["source"]), set for
        # every background session — including non-RCA ones like "team_routing"
        # that have no rca_context. Used to pick source-specific policy memories.
    )
    trigger_metadata: Optional[Dict[str, Any]] = (
        None  # The background trigger's metadata (source, Slack channel, ...).
        # Decides whether an answer may quote other users' chats: only in the web
        # app or a Slack DM (see services.monitor.chat_audit.private_answer_channel).
    )
    storage_chat_files: Optional[List[Dict[str, Any]]] = (
        None  # Files found in the chat's storage directory
    )
    placeholder_warning: bool = False  # Flag runtime placeholder detection
    last_tool_failure: Optional[Dict[str, Any]] = (
        None  # Most recent tool failure metadata
    )
    rca_ui_updates: Optional[List[Dict[str, Any]]] = (
        None  # Pending RCA context updates for UI injection
    )
    guardrail_blocked: bool = False  # Set by workflow when input rail blocks the message
    agent_error: Optional[str] = None  # Set when the agent stopped on an error it could not recover from
    permitted_tools: Optional[set] = None

    # --- Multi-agent orchestrator fields (defaults preserve single-agent behavior) ---
    triage_decision: Optional[Dict[str, Any]] = None
    subagent_inputs: List[Dict[str, Any]] = []
    finding_refs: Annotated[List[Dict[str, Any]], operator.add] = []
    synthesis_wave: int = 0
    # Per-wave decisions from the synthesis node (rationale, follow-ups). Used
    # to feed the orchestrator's own prior thoughts back into later synthesis
    # waves so the summary is grounded in the full investigation arc, not just
    # the most recent sub-agent findings.
    synthesis_history: List[Dict[str, Any]] = []

    model_config = ConfigDict(arbitrary_types_allowed=True)
