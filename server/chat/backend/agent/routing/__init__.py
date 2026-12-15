"""Model routing for background RCA.

A cheap model gathers evidence, the strong model writes the conclusion.
See ``middleware.ModelRoutingMiddleware`` for the per-step mechanics.
"""

from .config import RoutingSettings, load_settings
from .plan import Plan, PlanMode
from .tiers import Tiers, resolve_tiers

__all__ = [
    "Plan",
    "PlanMode",
    "RoutingSettings",
    "Tiers",
    "load_settings",
    "resolve_tiers",
]
