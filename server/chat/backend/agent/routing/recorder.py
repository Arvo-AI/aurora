"""Close out a routed run: verdict on the draft, cost, one row in the record."""

from __future__ import annotations

import logging
from typing import Any

from . import store
from .judge import judge_draft
from .middleware import RoutingTrace
from .plan import Plan, PlanMode
from .savings import RunCost, run_cost

logger = logging.getLogger(__name__)


def _verdict(trace: RoutingTrace, user_id: str, session_id: str, provider_mode: str | None):
    """Compare draft and final when the strong model reviewed a draft."""
    if not (trace.draft and trace.final and trace.concluded_by == "strong"):
        return None, ""
    judge = trace.plan.strong_model

    def invoke(prompt: str):
        from chat.backend.agent.providers import create_chat_model
        from chat.backend.agent.utils.llm_usage_tracker import tracked_invoke

        llm = create_chat_model(judge, temperature=0.0, streaming=False, provider_mode=provider_mode)
        return tracked_invoke(
            llm, prompt, user_id=user_id, session_id=session_id,
            model_name=judge, request_type="routing_verdict",
        )

    return judge_draft(trace.draft, trace.final, invoke=invoke)


def _concluded_by(trace: RoutingTrace) -> str | None:
    if trace.concluded_by:
        return trace.concluded_by
    # The router only notes who concluded on a routed run. On a strong-only
    # plan the strong model wrote everything.
    return None if trace.plan.routed else "strong"


def _final_report(trace: RoutingTrace) -> str | None:
    """The strong model's report, when it reviewed or replaced a cheap draft."""
    if trace.concluded_by != "strong" or not trace.draft:
        return None
    return trace.final[:20000] or None


def _cost(plan: Plan, user_id: str, session_id: str, usage_after_id: int) -> RunCost:
    """What the run cost and what it would have cost unrouted. Zero when the usage cannot be read."""
    try:
        calls = store.run_usage(user_id, session_id, usage_after_id)
    except Exception as exc:
        logger.warning("[ModelRouting] cost lookup failed: %s", exc)
        return RunCost(0.0, 0.0)
    if plan.routed:
        return run_cost(calls, plan.baseline_model or plan.strong_model)
    spent = round(sum(c["estimated_cost"] for c in calls), 6)
    return RunCost(spent, spent)


def finalize(
    state: Any,
    trace: RoutingTrace,
    *,
    usage_after_id: int,
    provider_mode: str | None,
    completed: bool,
) -> dict[str, Any] | None:
    """Record the run. Never raises: the investigation is already done."""
    try:
        plan = trace.plan
        user_id, session_id = state.user_id, state.session_id
        verdict, note = (None, "")
        if completed and plan.routed:
            verdict, note = _verdict(trace, user_id, session_id, provider_mode)

        cost = _cost(plan, user_id, session_id, usage_after_id)

        row = {
            "session_id": session_id,
            "incident_id": getattr(state, "incident_id", None),
            "incident_class": plan.incident_class,
            "source": plan.source,
            "severity": plan.severity,
            "plan_mode": plan.mode.value,
            "audit": plan.audit,
            "cheap_model": plan.cheap_model if plan.mode is not PlanMode.STRONG_ONLY else None,
            "strong_model": plan.strong_model,
            "baseline_model": plan.baseline_model or plan.strong_model,
            "plan_reason": plan.reason,
            "handoff_reason": trace.handoff_reason or None,
            "gather_steps": trace.gather_steps,
            "conclude_steps": trace.conclude_steps,
            "strong_tool_calls": trace.strong_tool_calls,
            "concluded_by": _concluded_by(trace) if completed else None,
            "verdict": verdict,
            "verdict_note": note or None,
            # Kept for the incident summary, which must follow the strong
            # model's report where the cheap model's notes disagree with it.
            "final_report": _final_report(trace) if completed else None,
            "actual_cost": cost.actual,
            "baseline_cost": cost.baseline,
        }
        if not store.insert_run(user_id, row):
            return None
        logger.info(
            "[ModelRouting] session=%s mode=%s handoff=%s review=%s verdict=%s cost=$%.4f baseline=$%.4f",
            session_id, plan.mode.value, trace.handoff_reason or "-", trace.review or "-", verdict or "-",
            cost.actual, cost.baseline,
        )
        return row
    except Exception as exc:
        logger.warning("[ModelRouting] could not close out the run: %s", exc)
        return None
