"""Which strong and cheap models an install can route between.

Routing never leaves the provider the operator chose: a Bedrock install stays
on Bedrock, a Vertex install on Vertex. The defaults below are the models each
provider serves through Aurora today; an operator can replace either side.
"""

from __future__ import annotations

import logging
import os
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


def _default_input_price(model: str) -> float | None:
    from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker

    row = LLMUsageTracker.MODEL_PRICING.get(model)
    return float(row["input"]) if row else None


def resolve_tiers(
    settings: RoutingSettings,
    *,
    provider_mode: str | None = None,
    configured_model: str | None = None,
    input_price: Callable[[str], float | None] = _default_input_price,
    env: Mapping[str, str] | None = None,
) -> Tiers:
    """Pick the strong model and the cheap candidates for this install.

    ``configured_model`` is the model background RCA runs on without routing
    (``RCA_MODEL``). When the operator already runs RCA on the provider's small
    model, the provider's large model becomes the strong side.
    """
    env = os.environ if env is None else env
    mode = provider_mode if provider_mode is not None else env.get("LLM_PROVIDER_MODE")
    configured_model = (configured_model or "").strip()
    family = _family_for(mode or "", configured_model)

    if (mode or "").strip().lower() == "ollama" or configured_model.startswith("ollama/"):
        return Tiers("", (), "Ollama serves local models at no token cost; routing has nothing to save.")

    default_strong, default_cheap = _FAMILY_DEFAULTS.get(family or "", ("", ()))
    cheap_pool = settings.cheap_models or default_cheap

    strong = settings.strong_model
    if not strong:
        strong = configured_model if configured_model and configured_model not in cheap_pool else default_strong
        # The configured model is itself a small model (priced like the cheap
        # pool): conclusions should come from the provider's large model.
        if default_strong and strong != default_strong:
            sp, dp = input_price(strong), input_price(default_strong)
            if sp is not None and dp is not None and sp * MIN_PRICE_RATIO <= dp:
                strong = default_strong
    if not strong:
        return Tiers("", (), "No strong model is known for this provider. Set one in the routing settings.")

    strong_price = input_price(strong)
    cheap: list[str] = []
    for candidate in cheap_pool:
        if candidate == strong or candidate in cheap:
            continue
        price = input_price(candidate)
        # Unknown price: the operator listed it on purpose, keep it. Known
        # price: it must be clearly cheaper than the strong model.
        if price is not None and strong_price is not None and price * MIN_PRICE_RATIO > strong_price:
            logger.info(
                "[ModelRouting] dropping %s: not at least %.0fx cheaper than %s",
                candidate, MIN_PRICE_RATIO, strong,
            )
            continue
        cheap.append(candidate)

    if not cheap:
        return Tiers(strong, (), f"No model clearly cheaper than {strong} is configured for this provider.")
    return Tiers(strong, tuple(cheap))
