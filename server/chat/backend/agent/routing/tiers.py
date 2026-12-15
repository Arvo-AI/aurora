"""Which strong and cheap models an install can route between.

Routing never leaves the provider the operator chose: a Bedrock install stays
on Bedrock, a Vertex install on Vertex. The defaults below are the models each
provider serves through Aurora today; an operator can replace either side.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Callable, Mapping

from .config import RoutingSettings

logger = logging.getLogger(__name__)

# family -> (strong, cheap candidates in preference order)
_FAMILY_DEFAULTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "anthropic": ("anthropic/claude-opus-5.5", ("anthropic/claude-haiku-5.5",)),
    "openai": ("openai/gpt-5.6-sol", ("openai/gpt-5.6-luna",)),
    "google": ("google/gemini-4-neon", ("google/gemini-3.5-flash-lite", "google/gemini-3.8-flash")),
    "vertex": ("vertex/gemini-4-neon", ("vertex/gemini-3.5-flash-lite", "vertex/gemini-3.8-flash")),
    "openrouter": (
        "anthropic/claude-opus-5.5",
        (
            "anthropic/claude-haiku-5.5",
            "openai/gpt-5.6-luna",
            "google/gemini-3.5-flash-lite",
        ),
    ),
}

# Provider mode -> family whose defaults apply.
_MODE_FAMILY = {
    "bedrock": "anthropic",
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "google",
    "vertex": "vertex",
    "openrouter": "openrouter",
}

# A cheap model has to cost this many times less than the strong one on input,
# or the pair is not worth a model switch.
MIN_PRICE_RATIO = 3.0


@dataclass(frozen=True)
class Tiers:
    strong: str
    cheap: tuple[str, ...]
    # Why routing cannot run, when cheap is empty.
    unavailable_reason: str = ""

    @property
    def available(self) -> bool:
        return bool(self.strong and self.cheap)


def _family_for(mode: str, configured_model: str) -> str | None:
    mode = (mode or "direct").strip().lower()
    if mode in _MODE_FAMILY:
        return _MODE_FAMILY[mode]
    if mode in ("direct", "auto"):
        prefix = configured_model.split("/", 1)[0] if "/" in configured_model else ""
        # bedrock/<id> under direct mode is the gateway: only the operator
        # knows which other ids it serves, so there are no defaults.
        if prefix in ("anthropic", "openai", "google", "vertex"):
            return prefix
    return None


def _price_key(model: str) -> str:
    """A model id without its provider spelling, so the canonical id and a
    provider's native id of the same model compare equal:
    ``anthropic/claude-opus-5.5`` and ``bedrock/us.anthropic.claude-opus-5-5``."""
    name = model.lower().rsplit("/", 1)[-1]
    family = name.find("claude")
    if family > 0:
        name = name[family:]
    return re.sub(r"-v\d+(:\d+)?$", "", name).replace(".", "-")


def _default_input_price(model: str) -> float | None:
    from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker

    pricing = LLMUsageTracker.MODEL_PRICING
    row = pricing.get(model)
    if row is None:
        # A native id has no row of its own: price it as its canonical model.
        key = _price_key(model)
        row = next((r for name, r in pricing.items() if _price_key(name) == key), None)
    return float(row["input"]) if row else None


def _registry_serving(mode: str) -> Callable[[str], str | None]:
    """Model -> the id the install's provider would call, or None when the
    provider this install is set to cannot serve it.

    Under a forced provider mode the registry falls back to the model's own
    provider for ids the forced one cannot serve. That fallback exists for
    auxiliary calls; for routing it would send alert data to another provider.
    """
    mode = (mode or "direct").strip().lower()

    def serving(model: str) -> str | None:
        from chat.backend.agent.providers import get_registry

        registry = get_registry()
        try:
            name = registry.resolve_provider_name(model, mode)
        except (RuntimeError, ValueError):
            return None
        if mode not in ("direct", "auto", "openrouter") and name != mode:
            return None
        provider = registry.get_provider(name)
        if provider is None:
            return None
        return f"{name}:{provider.get_native_model_name(model)}".lower()

    return serving


def resolve_tiers(
    settings: RoutingSettings,
    *,
    provider_mode: str | None = None,
    configured_model: str | None = None,
    input_price: Callable[[str], float | None] = _default_input_price,
    serving: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> Tiers:
    """Pick the strong model and the cheap candidates for this install.

    ``configured_model`` is the model background RCA runs on without routing
    (``RCA_MODEL``) and the default strong side. Routing on its defaults never
    brings in a model larger than that one: when RCA already runs on the
    provider's small model there is nothing to save, and a larger model for
    conclusions is the operator's explicit choice (``strong_model``).

    ``serving`` maps a model id to what the install's provider would call, or
    None when that provider cannot serve it. Two spellings of one model (the
    canonical id and the provider's native id) map to the same value.
    """
    env = os.environ if env is None else env
    mode = (provider_mode if provider_mode is not None else env.get("LLM_PROVIDER_MODE")) or ""
    configured_model = (configured_model or "").strip()
    if mode.strip().lower() == "ollama" or configured_model.startswith("ollama/"):
        return Tiers("", (), "Ollama serves local models at no token cost; routing has nothing to save.")

    serving = serving or _registry_serving(mode)
    family = _family_for(mode, configured_model) or ""
    default_strong, default_cheap = _FAMILY_DEFAULTS.get(family, ("", ()))
    cheap_pool = settings.cheap_models or default_cheap
    served = {m: serving(m) for m in dict.fromkeys((*cheap_pool, settings.strong_model, configured_model)) if m}

    strong, reason = _strong_side(
        settings.strong_model, configured_model, cheap_pool, default_strong, served, input_price
    )
    if not strong:
        return Tiers("", (), reason)
    cheap = _cheap_candidates(cheap_pool, strong, served.get(strong) or serving(strong), served, input_price)
    if not cheap:
        return Tiers(strong, (), f"No model clearly cheaper than {strong} is configured for this provider.")
    return Tiers(strong, tuple(cheap))


def _strong_side(
    explicit: str,
    configured_model: str,
    cheap_pool: tuple[str, ...],
    default_strong: str,
    served: Mapping[str, str | None],
    input_price: Callable[[str], float | None],
) -> tuple[str, str]:
    """The strong model, or ``("", why there is none)``."""
    if explicit:
        if served[explicit] is None:
            return "", f"{explicit} is not served by the provider this install is set to."
        return explicit, ""
    if configured_model and _is_small(configured_model, cheap_pool, default_strong, served, input_price):
        return "", (
            f"RCA already runs on {configured_model}, a small model, so routing has nothing to save. "
            "Set a strong model to have a larger one write the conclusions, at a higher cost."
        )
    strong = configured_model or default_strong
    return strong, "" if strong else "No strong model is known for this provider. Set one in the routing settings."


def _cheap_candidates(
    cheap_pool: tuple[str, ...],
    strong: str,
    strong_served: str | None,
    served: Mapping[str, str | None],
    input_price: Callable[[str], float | None],
) -> list[str]:
    """Candidates the provider serves that are another model than the strong one and clearly cheaper."""
    strong_price = input_price(strong)
    cheap: list[str] = []
    for candidate in cheap_pool:
        target = served[candidate]
        if target is None:
            logger.info("[ModelRouting] dropping %s: not served by this install's provider", candidate)
            continue
        if target == strong_served or candidate in (strong, *cheap):
            continue
        price = input_price(candidate)
        # Unknown price: the operator listed it on purpose, keep it. Known
        # price: it must be clearly cheaper than the strong model.
        too_dear = price is not None and strong_price is not None and price * MIN_PRICE_RATIO > strong_price
        if too_dear:
            logger.info(
                "[ModelRouting] dropping %s: not at least %.0fx cheaper than %s",
                candidate, MIN_PRICE_RATIO, strong,
            )
            continue
        cheap.append(candidate)
    return cheap


def _is_small(
    model: str,
    cheap_pool: tuple[str, ...],
    default_strong: str,
    served: Mapping[str, str | None],
    input_price: Callable[[str], float | None],
) -> bool:
    """True when ``model`` is one of the cheap candidates, or priced like one."""
    target = served.get(model)
    if model in cheap_pool or (target is not None and any(served.get(c) == target for c in cheap_pool)):
        return True
    if not default_strong or model == default_strong:
        return False
    price, large = input_price(model), input_price(default_strong)
    return price is not None and large is not None and price * MIN_PRICE_RATIO <= large
