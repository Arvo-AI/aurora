"""Pick the plan for one alert from the org's record.

Three rungs, cheapest last:

    strong_only            the strong model does everything
    gather_then_conclude   cheap gathers, strong verifies and concludes
    cheap_solo             cheap does everything; a share of runs is still reviewed

A new org starts on the middle rung. A cheap model earns the last rung per
kind of alert, by having its draft confirmed there. It loses the rung the same
way, because the reviewed share keeps the record current.
"""

from __future__ import annotations

import random
from typing import Any, Mapping, Sequence

from .config import RoutingSettings
from .plan import Plan, PlanMode
from .record import ModelRecord, Tally, model_record
from .tiers import Tiers

# Lower bound on "the cheap conclusion holds" needed to conclude alone. With
# nothing but confirmations it takes seven in a row.
SOLO_LOWER_BOUND = 0.80
# After a conclusion that did not hold (overturned in review, or marked wrong
# by a person), the next runs go back to the strong model until this many in
# a row have held. A long record does not outvote the newest failure.
SOLO_CLEAN_RUNS = 5
# Below this, on enough runs, the cheap model is wasting the gather phase.
DEMOTE_RATE = 0.25
DEMOTE_MIN_RUNS = 6
# Share of demoted alerts that still try the cheap model, so a better model
# or a fixed integration gets noticed.
RETRY_RATE = 0.10

# How much a wider record counts next to the exact kind of alert.
_SOURCE_WEIGHT = 0.5
_ORG_WEIGHT = 0.25


def _short(model: str) -> str:
    return model.split("/", 1)[-1]


def _sample(record: ModelRecord, rng: random.Random) -> float:
    """Thompson sample of how often this model's conclusion holds on this alert."""
    held = record.alert_class.held + _SOURCE_WEIGHT * record.source.held + _ORG_WEIGHT * record.org.held
    missed = (
        record.alert_class.missed + _SOURCE_WEIGHT * record.source.missed + _ORG_WEIGHT * record.org.missed
    )
    return rng.betavariate(1.0 + held, 1.0 + missed)


def is_demoted(seen: Tally) -> bool:
    """The cheap model's conclusions on this kind of alert almost never hold."""
    return seen.runs >= DEMOTE_MIN_RUNS and (seen.rate or 0.0) < DEMOTE_RATE


def may_conclude_alone(seen: Tally, clean_streak: int) -> bool:
    """The record on one kind of alert is good enough, and nothing failed lately."""
    return seen.lower_bound() >= SOLO_LOWER_BOUND and clean_streak >= min(SOLO_CLEAN_RUNS, seen.runs)


def _reviewed_reason(
    chosen: ModelRecord, strong: str, severity: str, recently_failed: bool, held_back: bool
) -> str:
    """Why the strong model concludes this one, in a line a person can read."""
    cheap, strong, seen = _short(chosen.model), _short(strong), chosen.alert_class
    if recently_failed:
        return (
            f"{cheap} gathers, {strong} concludes (a recent {cheap} conclusion on an alert like "
            f"this did not hold; it concludes alone again after {SOLO_CLEAN_RUNS} in a row do)"
        )
    if held_back:
        return f"{strong} always concludes {severity or 'these'} alerts"
    if seen.runs:
        return (
            f"{cheap} gathers, {strong} concludes "
            f"({cheap} held up on {seen.held:g} of {seen.runs} alerts like this so far)"
        )
    return f"{cheap} gathers, {strong} concludes (first alert like this)"


def choose_plan(
    settings: RoutingSettings,
    tiers: Tiers,
    *,
    incident_class_key: str,
    source: str,
    severity: str | None,
    rows: Sequence[Mapping[str, Any]],
    rng: random.Random | None = None,
) -> Plan:
    """``rows`` are the org's recent routing runs, newest first."""
    rng = rng or random.Random()  # NOSONAR - sampling which model to try, not a secret
    records = [
        model_record(list(rows), m, incident_class_key=incident_class_key, source=source)
        for m in tiers.cheap
    ]

    def plan(mode: PlanMode, record: ModelRecord | None, reason: str, audit: bool = False) -> Plan:
        return Plan(
            mode=mode,
            strong_model=tiers.strong,
            cheap_model=record.model if record else None,
            audit=audit,
            reason=reason,
            incident_class=incident_class_key,
            source=source,
            severity=(severity or "").strip().lower(),
        )

    # Every cheap model keeps failing on this kind of alert: stop paying for
    # a gather phase that gets thrown away.
    demoted = [r for r in records if is_demoted(r.alert_class)]
    if len(demoted) == len(records) and rng.random() >= RETRY_RATE:
        worst = demoted[0]
        return plan(
            PlanMode.STRONG_ONLY,
            None,
            f"{_short(worst.model)} held up on {worst.alert_class.held:g} of its last "
            f"{worst.alert_class.runs} alerts like this, so {_short(tiers.strong)} runs it all",
        )

    chosen = max(records, key=lambda r: _sample(r, rng))
    seen = chosen.alert_class

    severity = (severity or "").strip().lower()
    solo_allowed = settings.allow_cheap_solo and severity not in settings.strong_conclusion_severities
    earned = seen.lower_bound() >= SOLO_LOWER_BOUND
    recently_failed = earned and not may_conclude_alone(seen, chosen.clean_streak)
    if solo_allowed and earned and not recently_failed:
        audit = rng.random() < settings.audit_rate
        return plan(
            PlanMode.CHEAP_SOLO,
            chosen,
            f"{_short(chosen.model)} held up on {seen.held:g} of its last {seen.runs} alerts like this"
            + (f"; {_short(tiers.strong)} reviews this one" if audit else ", so it concludes alone"),
            audit=audit,
        )

    reason = _reviewed_reason(chosen, tiers.strong, severity, recently_failed, earned and not solo_allowed)
    return plan(PlanMode.GATHER_THEN_CONCLUDE, chosen, reason)
