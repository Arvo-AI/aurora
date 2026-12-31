"""
LangChain tool: load_skill

Allows the agent to load detailed integration guidance on-demand,
rather than having all guidance always present in the system prompt.
"""

import json
import logging
import threading
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Per-session tracking of already-loaded skills to avoid duplicate context
_loaded_skills: dict[str, set[str]] = {}
# Skills that are in the system prompt of the session's current run
_preloaded_skills: dict[str, set[str]] = {}
_loaded_skills_lock = threading.Lock()


def _session_key(user_id: str, session_id: str | None) -> str:
    return f"{user_id}:{session_id or 'default'}"


def clear_session_skills(user_id: str, session_id: str | None = None) -> None:
    """Clear loaded-skill tracking for a session (call on session end/reset)."""
    key = _session_key(user_id, session_id)
    with _loaded_skills_lock:
        _loaded_skills.pop(key, None)
        _preloaded_skills.pop(key, None)


def set_preloaded_skills(user_id: str, session_id: str | None, skill_ids=()) -> None:
    """Record which skills are in the system prompt of the run that is starting.

    An investigation's prompt is built with its connected integrations' skills in
    it. Without this, ``load_skill`` returns one of them a second time in full.
    Each run replaces the record of the run before: a follow-up in the same
    session gets a new prompt, which may hold none of them.
    """
    if not user_id:
        return
    key = _session_key(user_id, session_id)
    ids = {s for s in (skill_ids or ()) if s}
    with _loaded_skills_lock:
        if ids:
            _preloaded_skills[key] = ids
        else:
            _preloaded_skills.pop(key, None)


class LoadSkillArgs(BaseModel):
    """Arguments for the load_skill tool."""
    skill_id: str = Field(
        description=(
            "ID of the integration skill to load (from the CONNECTED INTEGRATIONS index). "
            "Examples: 'github', 'splunk', 'ovh', 'datadog', 'jenkins'."
        )
    )


def load_skill(skill_id: str, **kwargs) -> str:
    """
    Load detailed guidance for a connected integration.

    Call this when you need to use an integration's tools and want the full
    reference (commands, workflows, rules, investigation steps). The
    CONNECTED INTEGRATIONS index in your system prompt lists available skills.
    """
    user_id = kwargs.get("user_id")
    session_id = kwargs.get("session_id")
    if not user_id:
        logger.warning("load_skill called without user_id — with_user_context wrapper may have failed")
        return json.dumps({"error": "No user context available — this indicates a system configuration issue."})

    key = _session_key(user_id, session_id)

    try:
        from .registry import SkillRegistry

        registry = SkillRegistry.get_instance()

        # Normalize: strip dots/dashes/underscores/spaces for typo tolerance
        # (e.g. "incident.io" or "incident-io" → "incidentio")
        # No prefix matching — avoids false positives like "google" → "google_chat"
        if skill_id not in registry.get_all_skill_ids():
            normalized = skill_id.lower().replace("dot", ".").replace(".", "").replace("-", "").replace("_", "").replace(" ", "")
            for candidate in sorted(registry.get_all_skill_ids()):
                candidate_norm = candidate.lower().replace(".", "").replace("-", "").replace("_", "")
                if normalized == candidate_norm:
                    logger.info("load_skill normalized '%s' -> '%s'", skill_id, candidate)
                    skill_id = candidate
                    break

        # Dedup after canonicalization so aliases don't bypass cache
        with _loaded_skills_lock:
            if skill_id in _loaded_skills.get(key, ()) or skill_id in _preloaded_skills.get(key, ()):
                return (
                    f"Skill '{skill_id}' is already loaded in this conversation (it may be in your "
                    "instructions) — no need to reload."
                )

        result = registry.load_skill(skill_id, user_id)

        if not result.is_connected:
            all_ids = registry.get_all_skill_ids()
            if skill_id not in all_ids:
                connected = registry.get_connected_skill_ids(user_id)
                hint = f"Only these integrations have skills: {', '.join(connected)}. Cloud providers (aws, gcp, azure) use cloud_exec directly — no load_skill needed."
                return json.dumps({
                    "error": f"No skill '{skill_id}'. {hint}",
                    "available_skills": connected,
                })
            return json.dumps({
                "error": f"Integration '{skill_id}' is not connected for this user.",
                "hint": "Check the CONNECTED INTEGRATIONS index for available skills.",
                "available": registry.get_connected_skill_ids(user_id),
            })

        # Mark as loaded for this session
        with _loaded_skills_lock:
            if key not in _loaded_skills:
                _loaded_skills[key] = set()
            _loaded_skills[key].add(skill_id)

        return result.content

    except Exception:
        logger.exception("Error loading skill '%s'", skill_id)
        return json.dumps({"error": "Failed to load skill. Please retry or contact support if the issue persists."})
