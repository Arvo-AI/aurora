"""Routing settings: env defaults, overridden per org from the settings page."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from typing import Any, Mapping

logger = logging.getLogger(__name__)

ORG_PREFERENCE_KEY = "model_routing"

_TRUE = {"1", "true", "on", "yes"}


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(p.strip() for p in (value or "").split(",") if p.strip())


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class RoutingSettings:
    enabled: bool = False
    # Empty means "pick for the provider this install uses" (see tiers.py).
    strong_model: str = ""
    cheap_models: tuple[str, ...] = ()
    # Alert severities whose conclusion always comes from the strong model.
    strong_conclusion_severities: tuple[str, ...] = ("critical",)
    # The cheap model may conclude on its own once its record allows it.
    allow_cheap_solo: bool = True
    # Gather steps before the strong model takes over regardless.
    max_gather_steps: int = 40
    # Hand over before the cheap model's prompt crosses this many tokens.
    # Haiku 5.5 bills prompts above 100K tokens at five times the base rate.
    max_gather_prompt_tokens: int = 90_000
    # Share of cheap-solo runs the strong model still reviews.
    audit_rate: float = 0.15
    # Env settings are final: orgs cannot change them. For multi-tenant
    # installs where the operator pays for every org's tokens.
    locked: bool = False

    def to_public_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "strongModel": self.strong_model,
            "cheapModels": list(self.cheap_models),
            "strongConclusionSeverities": list(self.strong_conclusion_severities),
            "allowCheapSolo": self.allow_cheap_solo,
            "maxGatherSteps": self.max_gather_steps,
            "maxGatherPromptTokens": self.max_gather_prompt_tokens,
            "auditRate": self.audit_rate,
            "locked": self.locked,
        }


def settings_from_env(env: Mapping[str, str] | None = None) -> RoutingSettings:
    env = os.environ if env is None else env
    severities = _csv(env.get("MODEL_ROUTING_STRONG_SEVERITIES"))
    return RoutingSettings(
        enabled=(env.get("MODEL_ROUTING") or "").strip().lower() in _TRUE,
        strong_model=(env.get("MODEL_ROUTING_STRONG_MODEL") or "").strip(),
        cheap_models=_csv(env.get("MODEL_ROUTING_CHEAP_MODELS")),
        strong_conclusion_severities=tuple(s.lower() for s in severities) or ("critical",),
        allow_cheap_solo=(env.get("MODEL_ROUTING_ALLOW_CHEAP_SOLO") or "true").strip().lower() in _TRUE,
        max_gather_steps=_int(env.get("MODEL_ROUTING_MAX_GATHER_STEPS"), 40, 1, 500),
        max_gather_prompt_tokens=_int(
            env.get("MODEL_ROUTING_MAX_GATHER_PROMPT_TOKENS"), 90_000, 10_000, 2_000_000
        ),
        audit_rate=_float(env.get("MODEL_ROUTING_AUDIT_RATE"), 0.15, 0.0, 1.0),
        locked=(env.get("MODEL_ROUTING_LOCKED") or "").strip().lower() in _TRUE,
    )


def apply_overrides(base: RoutingSettings, overrides: Mapping[str, Any] | None) -> RoutingSettings:
    """Lay an org's saved settings over the env defaults. Unknown keys are ignored."""
    if not isinstance(overrides, Mapping):
        return base
    changes: dict[str, Any] = {}
    if isinstance(overrides.get("enabled"), bool):
        changes["enabled"] = overrides["enabled"]
    if isinstance(overrides.get("strongModel"), str):
        changes["strong_model"] = overrides["strongModel"].strip()
    if isinstance(overrides.get("cheapModels"), (list, tuple)):
        changes["cheap_models"] = tuple(
            str(m).strip() for m in overrides["cheapModels"] if str(m).strip()
        )
    if isinstance(overrides.get("strongConclusionSeverities"), (list, tuple)):
        changes["strong_conclusion_severities"] = tuple(
            str(s).strip().lower() for s in overrides["strongConclusionSeverities"] if str(s).strip()
        )
    if isinstance(overrides.get("allowCheapSolo"), bool):
        changes["allow_cheap_solo"] = overrides["allowCheapSolo"]
    if "maxGatherSteps" in overrides:
        changes["max_gather_steps"] = _int(overrides["maxGatherSteps"], base.max_gather_steps, 1, 500)
    if "maxGatherPromptTokens" in overrides:
        changes["max_gather_prompt_tokens"] = _int(
            overrides["maxGatherPromptTokens"], base.max_gather_prompt_tokens, 10_000, 2_000_000
        )
    if "auditRate" in overrides:
        changes["audit_rate"] = _float(overrides["auditRate"], base.audit_rate, 0.0, 1.0)
    return replace(base, **changes) if changes else base


def load_settings(org_id: str | None) -> RoutingSettings:
    """Settings for one org. A failed read falls back to the env defaults."""
    base = settings_from_env()
    if not org_id or base.locked:
        return base
    try:
        from utils.auth.stateless_auth import get_org_preference

        return apply_overrides(base, get_org_preference(org_id, ORG_PREFERENCE_KEY))
    except Exception as exc:
        logger.warning("[ModelRouting] could not read org settings, using env defaults: %s", exc)
        return base
