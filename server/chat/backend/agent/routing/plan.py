"""What a routed run is allowed to do."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class PlanMode(str, Enum):
    # The strong model runs every step. Routing changes nothing.
    STRONG_ONLY = "strong_only"
    # The cheap model gathers evidence, the strong model concludes.
    GATHER_THEN_CONCLUDE = "gather_then_conclude"
    # The cheap model runs every step, conclusion included.
    CHEAP_SOLO = "cheap_solo"


@dataclass(frozen=True)
class Plan:
    mode: PlanMode
    strong_model: str
    cheap_model: str | None = None
    # A cheap-solo run the strong model still reviews, so the record of how
    # often the cheap conclusion holds keeps being measured.
    audit: bool = False
    # One line a person can read on the incident: why this plan.
    reason: str = ""
    incident_class: str = ""
    # The model this RCA would have run on with routing off. Savings are
    # measured against it.
    baseline_model: str = ""
    source: str = ""
    severity: str = ""

    @property
    def routed(self) -> bool:
        return self.mode is not PlanMode.STRONG_ONLY and bool(self.cheap_model)

    @property
    def strong_concludes(self) -> bool:
        return self.mode is PlanMode.GATHER_THEN_CONCLUDE or (
            self.mode is PlanMode.CHEAP_SOLO and self.audit
        )
