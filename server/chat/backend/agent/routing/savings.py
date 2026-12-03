"""What a routed run cost, and what it would have cost with routing off."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

Pricer = Callable[..., float]


def _default_pricer(input_tokens, output_tokens, model, *, cached_input_tokens=0, cache_write_tokens=0) -> float:
    from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker

    return LLMUsageTracker.calculate_cost(
        input_tokens, output_tokens, model,
        cached_input_tokens=cached_input_tokens, cache_write_tokens=cache_write_tokens,
    )


@dataclass(frozen=True)
class RunCost:
    actual: float
    baseline: float

    @property
    def saved(self) -> float:
        return self.baseline - self.actual


def run_cost(
    calls: Sequence[Mapping[str, Any]],
    baseline_model: str,
    *,
    price: Pricer = _default_pricer,
) -> RunCost:
    """``calls`` are the run's usage rows, oldest first, each with
    ``routing_phase``, token counts and ``estimated_cost``.

    ``baseline_model`` is the model the RCA runs on with routing off. When the
    operator named a larger strong model than that, the baseline is lower than
    what the run cost and ``saved`` is negative.

    The baseline is an estimate and leans low:
    - every gather call is repriced on the baseline model with the same tokens
      and the same cache hits;
    - of the strong model's own calls only the last one is counted, as a fully
      cached read. Its extra verification calls and the uncached read of the
      hand-off are costs routing added, so they stay out of the baseline.
    """
    actual = sum(float(c.get("estimated_cost") or 0.0) for c in calls)
    baseline = 0.0
    conclude = [c for c in calls if c.get("routing_phase") in ("conclude", "review")]
    for call in calls:
        if call.get("routing_phase") != "gather":
            continue
        baseline += price(
            int(call.get("input_tokens") or 0),
            int(call.get("output_tokens") or 0),
            baseline_model,
            cached_input_tokens=int(call.get("cache_read_tokens") or 0),
            cache_write_tokens=int(call.get("cache_write_tokens") or 0),
        )
    if conclude:
        last = conclude[-1]
        tokens = int(last.get("input_tokens") or 0)
        baseline += price(tokens, int(last.get("output_tokens") or 0), baseline_model, cached_input_tokens=tokens)
    return RunCost(actual=round(actual, 6), baseline=round(baseline, 6))


@dataclass(frozen=True)
class Projection:
    investigations: int
    actual: float
    routed: float


def project_routing(
    calls: Sequence[Mapping[str, Any]],
    *,
    strong_model: str,
    cheap_model: str,
    price: Pricer = _default_pricer,
) -> Projection:
    """What past unrouted investigations cost, and about what they would have cost routed.

    Per investigation: every call but the last is repriced on the cheap model
    with the same tokens and cache hits, one call at a time (long-prompt
    pricing applies per request, not to their sum); the last call becomes the strong
    model reading the whole context uncached and writing the same answer.
    Extra verification calls by the strong model are not predicted, so the
    routed figure is a floor.
    """
    sessions: dict[str, list[Mapping[str, Any]]] = {}
    for call in calls:
        sessions.setdefault(str(call.get("session_id")), []).append(call)

    actual = routed = 0.0
    for session_calls in sessions.values():
        actual += sum(float(c.get("estimated_cost") or 0.0) for c in session_calls)
        *gather, last = session_calls
        for call in gather:
            routed += price(
                int(call.get("input_tokens") or 0),
                int(call.get("output_tokens") or 0),
                cheap_model,
                cached_input_tokens=int(call.get("cache_read_tokens") or 0),
                cache_write_tokens=int(call.get("cache_write_tokens") or 0),
            )
        tokens = int(last.get("input_tokens") or 0)
        routed += price(tokens, int(last.get("output_tokens") or 0), strong_model, cache_write_tokens=tokens)
    return Projection(len(sessions), round(actual, 4), round(routed, 4))
