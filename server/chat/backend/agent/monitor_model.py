"""Model choice for a monitor Action run (an Action whose trigger_config has "monitor": true)."""

from typing import Callable, Optional

# Same catalog id as ModelConfig.RCA_MODEL's cost-optimized default; model_mapper
# maps it to the Anthropic and OpenRouter native names.
MONITOR_HAIKU_MODEL = "anthropic/claude-haiku-5.5"


def pick_monitor_model(
    override: Optional[str],
    provider_mode: Optional[str],
    main_model: Optional[str],
    cheap_fallback: Callable[[], str],
) -> str:
    """MONITOR_MODEL if set, else Haiku where this provider mode can call it, else cheap_fallback()."""
    pinned = (override or "").strip()
    if pinned:
        return pinned
    mode = (provider_mode or "direct").strip().lower()
    main = (main_model or "").strip()
    if mode in ("bedrock", "anthropic", "openrouter"):
        return MONITOR_HAIKU_MODEL
    # direct/auto follow MAIN_MODEL's provider: Haiku only when that is Anthropic (or unset).
    if mode in ("direct", "auto") and (not main or main.startswith("anthropic/")):
        return MONITOR_HAIKU_MODEL
    return cheap_fallback()
