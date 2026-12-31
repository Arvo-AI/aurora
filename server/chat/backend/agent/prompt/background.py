from __future__ import annotations

import os
import re
import logging
from typing import Any, Dict, List, Optional

from chat.backend.agent.skills.loader import (
    load_core_prompt,
    resolve_template,
    CORE_SKILLS_DIR,
    BACKGROUND_RCA_DIR,
)

logger = logging.getLogger(__name__)


# Trigger sources that speak on a chat platform get a platform-specific
# "critical requirements" segment (reply format, threading); every other source
# gets the general one. Add a platform by adding one entry.
TEXT_SOURCE = "text"
_SOURCE_SEGMENTS: Dict[str, str] = {
    "slack": "background_source_slack",
    "teams": "background_source_teams",
    "google_chat": "background_source_google_chat",
    TEXT_SOURCE: "background_source_text",
}


def _append_segment(
    parts: List[str],
    segment_name: str,
    base_dir: str = BACKGROUND_RCA_DIR,
    context: Optional[Dict[str, Any]] = None,
    leading_blank: bool = False,
    trailing_blank: bool = False,
) -> None:
    """Load a segment .md file and append it to the prompt parts list."""
    try:
        content = load_core_prompt(base_dir, segments=[segment_name]).strip()
    except Exception as e:
        logger.warning(f"Failed to load segment '{segment_name}': {e}")
        return

    if not content:
        return

    if context:
        try:
            content = resolve_template(content, context)
        except Exception as e:
            logger.warning("Failed to render segment '%s': %s", segment_name, e)
            return

    if leading_blank:
        parts.append("")
    parts.append(content)
    if trailing_blank:
        parts.append("")


_MAX_CLUSTERS_IN_PROMPT = 20
_ID_SHOWN_WHOLE = re.compile(r"[A-Za-z0-9._:/@-]{1,128}")


def _connected_clusters_segment(state: Optional[Any], user_id: str) -> str:
    """The connected Kubernetes clusters, so an investigation need not ask for them.

    Without this most investigations spend their whole first turn on
    ``get_connected_clusters``, whose answer is a few lines. "" when the
    switch is off, nothing is connected, or the lookup fails: the tool is
    still there.
    """
    try:
        from chat.backend.agent.rca_switches import TRIMS, investigation_switch
        from utils.auth.connector_access import may_use
        if not investigation_switch(TRIMS, state) or not may_use(user_id, "onprem"):
            return ""
        import json
        from chat.backend.agent.tools.list_clusters_tool import get_connected_clusters

        clusters = json.loads(get_connected_clusters(user_id=user_id)).get("clusters") or []
        if not clusters:
            return ""
        from services.graph.service_names import name_shaped

        lines = ["CONNECTED KUBERNETES CLUSTERS (use these cluster_id values directly; "
                 "get_connected_clusters gives each cluster's notes):"]
        # An id is used as written, so a cluster whose id cannot be shown whole is not listed
        listed = [c for c in clusters if _ID_SHOWN_WHOLE.fullmatch(str(c.get("cluster_id") or ""))]
        if not listed:
            return ""
        for cluster in listed[:_MAX_CLUSTERS_IN_PROMPT]:
            # A name and its notes are text any member who may connect a cluster can set, and this
            # is the system prompt of someone else's run. A name is shown when it is one word; a
            # name that reads as a sentence and the notes stay behind the tool.
            name = str(cluster.get("name") or "").strip()
            named = f"{name}: " if name_shaped(name) and len(name) <= 100 else ""
            source = " ".join(str(cluster.get("source") or "").split())[:40]
            lines.append(f"- {named}cluster_id={cluster['cluster_id']}, source={source}")
        more = len(clusters) - len(listed[:_MAX_CLUSTERS_IN_PROMPT])
        if more:
            lines.append(f"- ... and {more} more: call get_connected_clusters")
        return "\n".join(lines)
    except Exception:
        logger.warning("Could not list connected clusters for the prompt", exc_info=True)
        return ""


def _note_preloaded_skills(state: Any, skill_ids=()) -> None:
    """Tell ``load_skill`` which skills this run's prompt holds: none unless said otherwise."""
    from chat.backend.agent.skills.load_skill_tool import set_preloaded_skills
    set_preloaded_skills(getattr(state, 'user_id', None), getattr(state, 'session_id', None), skill_ids)


def build_background_mode_segment(state: Optional[Any]) -> str:
    """Build background mode instructions for RCA or prediscovery chats."""
    if not state:
        return ""
    _note_preloaded_skills(state)

    if not getattr(state, 'is_background', False):
        return ""

    if getattr(state, 'trigger_source', None) == TEXT_SOURCE:
        # A person's question, not an alert: how to talk by text, and none of the
        # investigation's mandates below.
        text_parts: List[str] = []
        _append_segment(text_parts, _SOURCE_SEGMENTS[TEXT_SOURCE])
        from utils.auth.stateless_auth import get_user_display_name
        name = " ".join((get_user_display_name(getattr(state, 'user_id', None)) or "").split())[:80]
        if name:
            text_parts.append(f"The person texting is {name}.")
        aurora = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
        if aurora:
            text_parts.append(f"An incident's link is {aurora}/incidents/ and its whole id: every character, or no link.")
        from utils.notifications import person_alerts
        if person_alerts.is_on_for(getattr(state, 'user_id', None)):
            _append_segment(text_parts, "background_text_alerts", leading_blank=True)
        # Last, because it changes: "mute it until tomorrow" is a date and time to the tool.
        text_parts.append("\nIt is now %s for them. Tools take and give UTC." % person_alerts.local_time(getattr(state, 'user_id', None)))
        return "\n".join(text_parts)

    rca_context = getattr(state, 'rca_context', None)
    if not rca_context:
        return ""

    source = rca_context.get('source', '').lower()
    providers = rca_context.get('providers', [])
    integrations = rca_context.get('integrations', {})

    from chat.backend.agent.utils.state import QUESTION_SOURCES
    if source in QUESTION_SOURCES:
        # A standing question, not an alert: the connected integrations' skills and
        # the memory contract, and none of the mandates below (list every
        # provider, state a root cause, give remediation steps).
        question_parts: List[str] = [build_action_mode_segment(state)]
        _append_segment(question_parts, "memory", leading_blank=True, base_dir=CORE_SKILLS_DIR)
        return "\n".join(question_parts)

    source_display = "USER-REPORTED INCIDENT" if source == "chat" else f"{source.upper()} alert"
    providers_display = ", ".join(providers) if providers else "None"
    providers_tools_display = ", ".join(providers) if providers else "none"

    parts: List[str] = []
    _append_segment(
        parts,
        "background_header",
        context={
            "source_display": source_display,
            "providers_display": providers_display,
        },
        trailing_blank=True,
    )
    _append_segment(
        parts,
        "background_provider_tools",
        context={"providers_tools_display": providers_tools_display},
        leading_blank=True,
    )

    # Load integration-specific RCA guidance from skill files
    user_id = rca_context.get('user_id', '')
    if user_id:
        try:
            from chat.backend.agent.skills.registry import SkillRegistry
            registry = SkillRegistry.get_instance()
            preloaded: set = set()
            rca_skills_content = registry.load_skills_for_rca(
                user_id=user_id,
                source=source,
                providers=providers,
                integrations=integrations,
                alert_details=rca_context.get('trigger_metadata', {}),
                loaded_out=preloaded,
            )
            if rca_skills_content:
                parts.extend(["", rca_skills_content])
            # These skills are now in the prompt: load_skill must not send them again
            from chat.backend.agent.rca_switches import TRIMS, investigation_switch
            if investigation_switch(TRIMS, state):
                _note_preloaded_skills(state, preloaded)
        except Exception as e:
            logger.warning(f"Failed to load RCA skills: {e}")
        clusters = _connected_clusters_segment(state, user_id)
        if clusters:
            parts.extend(["", clusters])
    else:
        logger.warning("Skipping RCA skill loading — user_id missing from rca_context")

    # Integration-specific guidance (Splunk, Datadog, GitHub, Jira, etc.)
    # now loaded from skill files above via SkillRegistry.load_skills_for_rca().

    # Memory behavioral contract — shared with foreground chat (single source of truth)
    _append_segment(parts, "memory", leading_blank=True, base_dir=CORE_SKILLS_DIR)
    _append_segment(parts, "background_vm_access", leading_blank=True)
    _append_segment(
        parts,
        "background_context_update",
        leading_blank=True,
        trailing_blank=True,
    )

    # Critical requirements - MUST complete all before stopping
    _source_segment = _SOURCE_SEGMENTS.get(source)
    if _source_segment:
        _append_segment(parts, _source_segment, leading_blank=True)
        if source == "slack" and (rca_context.get("trigger_metadata") or {}).get("follows_rca"):
            # Asked in the investigation's own chat: the report is rewritten and
            # posted afterwards, so the answer need not be the report.
            _append_segment(parts, "background_slack_follow_up", leading_blank=True)
    else:
        _append_segment(
            parts,
            "background_source_general",
            context={"providers_display": providers_display},
            leading_blank=True,
        )

        # Non-Anthropic models often don't produce text between tool calls unless instructed to
        model_name = (getattr(state, 'model', '') or '').lower()
        if model_name and not model_name.startswith("anthropic/"):
            _append_segment(parts, "background_source_general_non_anthropic")

        _append_segment(parts, "background_source_general_footer")

    check_step = _after_rca_check_step(getattr(state, 'incident_id', None))
    if check_step:
        parts.extend(["", check_step])

    return "\n".join(parts)


def _after_rca_check_step(incident_id: Optional[str]) -> str:
    """The instruction to leave a check behind once the RCA is concluded.

    It used to live in the postmortem, which runs only when someone clicks
    Resolve. Teams that read the RCA in Slack never do, so no check was ever
    written. Here it runs at the end of every RCA on an incident.
    """
    if not incident_id:
        return ""
    from services.detection import checks_enabled
    if not checks_enabled():
        return ""
    return (
        "AFTER YOUR CONCLUSION: if the investigation shows one read-only command that would have "
        "caught this problem earlier, save it with save_detection_check (origin_kind \"incident\", "
        "origin_ref \"INC " + str(incident_id) + "\"). Aurora then runs it by itself. If the signal "
        "is in logs or metrics, write the command with {from} and {to} for its time span and set "
        "window_seconds: Aurora replays it over this incident first and refuses it if it would not "
        "have caught it. Do not adjust a threshold just to fit this one incident. If no such "
        "command is clear, write one line saying so (\"No clear check for this incident.\") and "
        "save nothing."
    )


def build_action_mode_segment(state: Optional[Any]) -> str:
    """Build action mode segment: eager-loaded skills, no RCA mandates."""
    if not state:
        return ""

    rca_context = getattr(state, 'rca_context', None)
    if not rca_context:
        return ""

    providers = rca_context.get('providers', [])
    integrations = rca_context.get('integrations', {})
    user_id = rca_context.get('user_id', '')

    parts: List[str] = [
        "INTEGRATIONS PRE-LOADED — do NOT call load_skill(), skills are already available.",
    ]

    if user_id:
        try:
            from chat.backend.agent.skills.registry import SkillRegistry
            registry = SkillRegistry.get_instance()
            skills_content = registry.load_skills_for_rca(
                user_id=user_id,
                source='action',
                providers=providers,
                integrations=integrations,
            )
            if skills_content:
                parts.append(skills_content)
        except Exception as e:
            logger.warning("Failed to load skills for action: %s", e)

    return "\n\n".join(parts)
