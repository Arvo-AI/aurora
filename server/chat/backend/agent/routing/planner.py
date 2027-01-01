"""Decide whether, and how, one agent run is routed."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from . import store
from .config import RoutingSettings, load_settings
from .plan import Plan
from .policy import choose_plan
from .record import incident_class
from .tiers import resolve_tiers

logger = logging.getLogger(__name__)

# Background runs that are conversations or one-off actions, not alert
# investigations. They keep the model they were given.
_UNROUTED_SOURCES = frozenset(
    {"slack", "teams", "google_chat", "action", "text", "monitor_request", "monitor_question", "monitor_checks",
     "auto_monitors"}
)
_UNROUTED_FLAGS = (
    "is_postmortem_action",
    "is_hpa_vpa_action",
    "is_coverage_scan_action",
    "is_monitor_request",
    "is_pr_review",
)


def is_alert_investigation(state: Any) -> bool:
    """True for a background RCA of an incident, from an alert or triggered by hand."""
    if not getattr(state, "is_background", False):
        return False
    context = getattr(state, "rca_context", None)
    if not isinstance(context, dict):
        return False
    source = str(context.get("source") or "").lower()
    if not source or source in _UNROUTED_SOURCES:
        return False
    # "chat" is also the source of an RCA a person triggers on an incident.
    # Without an incident it is a conversation.
    if source == "chat" and not getattr(state, "incident_id", None):
        return False
    return not any(getattr(state, flag, False) for flag in _UNROUTED_FLAGS)


def _org_id(state: Any) -> str | None:
    org_id = getattr(state, "org_id", None)
    if org_id:
        return org_id
    try:
        from utils.auth.stateless_auth import get_org_id_for_user

        return get_org_id_for_user(getattr(state, "user_id", None))
    except Exception as exc:
        logger.debug("[ModelRouting] org lookup failed: %s", exc)
        return None


def plan_for_state(
    state: Any,
    *,
    configured_model: str,
    provider_mode: str | None,
) -> tuple[Plan | None, RoutingSettings | None]:
    """The plan for this run, or ``(None, None)`` when it runs unrouted."""
    if not is_alert_investigation(state):
        return None, None
    settings = load_settings(_org_id(state))
    if not settings.enabled:
        return None, None

    tiers = resolve_tiers(settings, provider_mode=provider_mode, configured_model=configured_model)
    if not tiers.available:
        logger.info("[ModelRouting] not routing: %s", tiers.unavailable_reason)
        return None, None

    features = store.incident_features(state.user_id, getattr(state, "incident_id", None))
    source = str(features.get("source") or state.rca_context.get("source") or "").lower()
    plan = choose_plan(
        settings,
        tiers,
        incident_class_key=incident_class(source, features.get("title")),
        source=source,
        severity=features.get("severity"),
        rows=store.recent_runs(state.user_id),
    )
    return replace(plan, baseline_model=configured_model), settings
