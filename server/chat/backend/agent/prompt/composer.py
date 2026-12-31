from __future__ import annotations

import logging
import os
from typing import Any, Optional, Tuple

from .background import TEXT_SOURCE, build_background_mode_segment
from .context_fetchers import build_manual_vm_access_segment
from services.memory.index_builder import build_memory_index
from .provider_rules import (
    build_ephemeral_rules,
    build_failure_recovery_segment,
    build_long_documents_note,
    build_model_overlay_segment,
    build_prerequisite_segment,
    build_provider_constraints,
    build_provider_context_segment,
    build_regional_rules,
    build_terraform_validation_segment,
)
from .schema import PromptSegments

_RCA_SECTIONS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "rca_sections")
)

_RCA_SECTION_ORDER = [
    "identity",
    "investigation",
    "context_mgmt",
    "error_recovery",
    "evidence_standard",
    "conclusion_gate",
    "remediation",
]


def _build_rca_system_prompt() -> str:
    """Assemble the background RCA system prompt from rca_sections/*.md."""
    parts = []
    for name in _RCA_SECTION_ORDER:
        path = os.path.join(_RCA_SECTIONS_DIR, f"{name}.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        if content:
            parts.append(content)

    return "\n\n".join(parts)


# The interactive prompt's segments a text goes without: a minimum of 10 to 15 tool
# calls, and a report format that points at output panels a phone does not have.
_NOT_BY_TEXT = frozenset({"investigation", "behavioral_rules"})


def build_system_invariant(is_background: bool = False, is_text: bool = False) -> str:
    """Build the system prompt for interactive chat, a question by text, or background RCA mode."""
    from chat.backend.agent.skills.loader import load_core_prompt

    if is_background:
        return _build_rca_system_prompt()

    core_dir = os.path.normpath(
        os.path.join(os.path.dirname(__file__), os.pardir, "skills", "core")
    )
    segments = [
        "identity",
        "security",
        "memory",
        "tool_selection",
        "ssh_access",
        "cloud_access",
        "error_handling",
        "investigation",
        "behavioral_rules",
    ]
    return load_core_prompt(core_dir, segments=[s for s in segments if not (is_text and s in _NOT_BY_TEXT)])


# Segments a background investigation's prompt leaves out.
RCA_OMITTED_SEGMENTS = ("terraform_validation", "failure_recovery")

# The service map and Postgres are asked at the start of a run. If they are slow, the run does not wait.
_GRAPH_CONTEXT_TIMEOUT_SECONDS = 5.0


def _alert_message(messages) -> str:
    """The message of this run that carries the alert, or "".

    It is not always the first: a queued alert's run opens with a summary, and
    a continued one with what the earlier run left. Their words (a heading, a
    tool's output) are not what the alert is on.
    """
    from chat.background.rca_prompt_builder import alert_title_and_payload
    from chat.backend.agent.routing.signals import message_text

    for message in messages:
        as_dict = message if isinstance(message, dict) else {}
        if (getattr(message, "type", None) or as_dict.get("type") or as_dict.get("role")) not in ("human", "user"):
            continue
        text = message_text(as_dict.get("content") if as_dict else getattr(message, "content", ""))
        if alert_title_and_payload(text) is not None:
            return text
    return ""


def _graph_context(state: Optional[Any], user_id: str) -> str:
    """The service-graph pack for this run, or "" to use the memory index as before."""
    try:
        from chat.backend.agent.rca_switches import GRAPH_CONTEXT, investigation_switch
        if not investigation_switch(GRAPH_CONTEXT, state):
            return ""
        import contextvars
        from concurrent.futures import ThreadPoolExecutor
        from services.graph.rca_context import build_graph_context

        alert = _alert_message(getattr(state, "messages", None) or [])
        if not alert:
            return ""
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="graph-context")
        try:
            # In a copy of this context: the access a run is pinned to (a Slack guest's) goes with it
            future = pool.submit(
                contextvars.copy_context().run, build_graph_context, user_id, alert,
                session_id=getattr(state, "session_id", None),
                current_incident_id=getattr(state, "incident_id", None),
            )
            return future.result(timeout=_GRAPH_CONTEXT_TIMEOUT_SECONDS) or ""
        finally:
            # Do not wait for a query that is still running
            pool.shutdown(wait=False)
    except Exception:
        logging.warning("Service graph context unavailable; using the memory index", exc_info=True)
        return ""


def build_prompt_segments(
    provider_preference: Optional[Any],
    mode: Optional[str],
    has_zip_reference: bool,
    state: Optional[Any] = None,
) -> PromptSegments:
    _, _, provider_constraints = build_provider_constraints(provider_preference)

    # Detect background type: actions get full invariant, RCA gets trimmed
    is_background = bool(state and getattr(state, 'is_background', False))
    rca_context = getattr(state, 'rca_context', None) or {}
    from chat.backend.agent.utils.state import JOB_SOURCES
    is_action = rca_context.get('source') in JOB_SOURCES
    # A question by text runs in the background, but a person asked it: the
    # interactive prompt, as in the web chat.
    is_text = is_background and getattr(state, 'trigger_source', None) == TEXT_SOURCE
    is_rca = is_background and not is_action and not is_text

    # Actions need tool_selection, cloud_access, ssh_access — use full invariant
    system_invariant = build_system_invariant(is_background=is_rca, is_text=is_text)

    provider_context = build_provider_context_segment(
        provider_preference=provider_preference,
        selected_project_id=getattr(state, 'selected_project_id', None) if state else None,
        mode=mode,
    )

    prerequisite_checks = build_prerequisite_segment(
        provider_preference=provider_preference,
        selected_project_id=getattr(state, 'selected_project_id', None) if state else None,
    )

    terraform_validation = build_terraform_validation_segment(state)

    model_overlay = build_model_overlay_segment(
        getattr(state, 'model', None) if state else None,
        provider_preference=provider_preference,
    )

    failure_recovery = build_failure_recovery_segment(state)
    manual_vm_access = build_manual_vm_access_segment(getattr(state, "user_id", None))

    # Build background mode segment: action-specific or RCA
    if is_action:
        from .background import build_action_mode_segment
        background_mode = build_action_mode_segment(state)
    else:
        background_mode = build_background_mode_segment(state)

    # Build skills index for interactive chat — agent calls load_skill on demand
    integration_index = ""
    if state and hasattr(state, 'user_id') and (is_text or not is_background):
        try:
            from chat.backend.agent.skills.registry import SkillRegistry
            registry = SkillRegistry.get_instance()
            integration_index = registry.build_index(state.user_id)
        except Exception as e:
            logging.warning(f"Failed to build skills index: {e}")

    # Build memory index for authenticated users (static TOC of title + description).
    # The injector's full-content memories are appended in agent.py after this returns.
    memory_context = ""
    user_id = getattr(state, "user_id", None) if state else None
    caller = ""
    if user_id:
        try:
            from utils.auth.connector_access import describe_caller
            caller = describe_caller(user_id)
        except Exception:
            logging.exception("Failed to describe the caller for the prompt")
    if user_id:
        # An alert investigation gets what the service graph knows about the alert's
        # services in place of the whole index, when the graph can supply it.
        memory_context = _graph_context(state, user_id)
        if not memory_context:
            try:
                memory_context = build_memory_index(user_id) or ""
            except Exception:
                logging.exception("Failed to build memory index for prompt")
                memory_context = ""
        # The asker's own notes: only in a chat they started themselves.
        try:
            from services.memory.personal import build_personal_memory, personal_owner
            if (not is_background or is_text) and personal_owner(user_id):
                personal_memory = build_personal_memory(user_id)
                memory_context = "\n\n".join(p for p in (memory_context, personal_memory) if p)
        except Exception:
            logging.exception("Failed to build personal memory for prompt")

    # Build org-level command policy segment
    security_policy = ""
    if state and hasattr(state, 'user_id'):
        try:
            from utils.auth.stateless_auth import get_org_id_for_user
            from utils.auth.command_policy import get_policy_prompt_text
            org_id = get_org_id_for_user(state.user_id)
            if org_id:
                security_policy = get_policy_prompt_text(org_id)
        except Exception as e:
            logging.error("Failed to build security policy segment: %s", e)
            security_policy = (
                "IMPORTANT: This organization has command policies but they could not be loaded. "
                "Warn the user before running commands, as they may be denied by policy enforcement."
            )

    return PromptSegments(
        system_invariant=system_invariant,
        provider_constraints=provider_constraints,
        regional_rules=build_regional_rules(),
        ephemeral_rules=build_ephemeral_rules(mode),
        long_documents_note=build_long_documents_note(has_zip_reference),
        provider_context=provider_context,
        prerequisite_checks=prerequisite_checks,
        terraform_validation=terraform_validation,
        model_overlay=model_overlay,
        failure_recovery=failure_recovery,
        background_mode=background_mode,
        manual_vm_access=manual_vm_access,
        knowledge_base_memory=memory_context,
        integration_index=integration_index,
        security_policy=security_policy,
        caller=caller,
        is_rca_background=is_rca,
    )


_POLICY_REMINDER = (
    "REMINDER: Commands that violate the organization policy will be rejected. "
    "Do not attempt workarounds."
)


def assemble_system_prompt_parts(segments: PromptSegments) -> Tuple[str, str]:
    """Split the system prompt into a static prefix and a dynamic suffix.

    The prompt-cache breakpoint goes between them, so the static part must stay
    byte-identical across sessions: no clock, no incident/org data, no unordered
    iteration. Anything per user, per incident or time-dependent goes in dynamic.
    """
    static_parts = [
        part
        for part in (
            segments.system_invariant,
            segments.provider_constraints,
            segments.regional_rules,
        )
        if part
    ]

    is_rca_background = segments.is_rca_background
    dynamic_parts = [
        part
        for part in (
            segments.caller,
            segments.security_policy,
            segments.background_mode,
            segments.knowledge_base_memory,
            segments.ephemeral_rules,
            segments.model_overlay,
            segments.provider_context,
            segments.manual_vm_access,
            segments.integration_index,
            segments.prerequisite_checks,
            segments.long_documents_note,
            *("" if is_rca_background else getattr(segments, name) for name in RCA_OMITTED_SEGMENTS),
            _POLICY_REMINDER if segments.security_policy else "",
        )
        if part
    ]
    return "\n".join(static_parts), "\n".join(dynamic_parts)


def assemble_system_prompt(segments: PromptSegments) -> str:  # main prompt builder
    """Full system prompt as one string: static prefix, then the dynamic suffix."""
    return "\n".join(part for part in assemble_system_prompt_parts(segments) if part)
