"""The org-facing view of routing: what it saved and what it has learned."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .policy import DEMOTE_MIN_RUNS, DEMOTE_RATE, SOLO_LOWER_BOUND
from .record import FAILED_HANDOFFS, tally

STATUS_SOLO = "concludes_alone"
STATUS_REVIEWED = "strong_concludes"
STATUS_OFF = "strong_only"


def summarize(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    routed = [r for r in runs if r.get("cheap_model")]
    actual = sum(r["actual_cost"] for r in runs)
    baseline = sum(r["baseline_cost"] for r in runs)
    reviewed = [r for r in routed if r.get("verdict")]
    return {
        "runs": len(runs),
        "routedRuns": len(routed),
        "actualCost": round(actual, 4),
        "baselineCost": round(baseline, 4),
        "saved": round(baseline - actual, 4),
        "savedPercent": round(100 * (baseline - actual) / baseline, 1) if baseline > 0 else 0.0,
        "reviewedDrafts": len(reviewed),
        "confirmedDrafts": sum(1 for r in reviewed if r["verdict"] == "confirmed"),
        "refinedDrafts": sum(1 for r in reviewed if r["verdict"] == "refined"),
        "overturnedDrafts": sum(1 for r in reviewed if r["verdict"] == "overturned"),
        "soloRuns": sum(1 for r in routed if r.get("concluded_by") == "cheap"),
        # The cheap model got stuck or failed and the strong model finished the run.
        "rescues": sum(1 for r in routed if r.get("handoff_reason") in FAILED_HANDOFFS),
    }


def learned(runs: Sequence[Mapping[str, Any]], *, allow_solo: bool = True) -> list[dict[str, Any]]:
    """One line per (cheap model, kind of alert): its record and where it stands."""
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:  # newest first
        if run.get("cheap_model"):
            groups.setdefault((run["cheap_model"], run.get("incident_class") or ""), []).append(run)

    lines = []
    for (model, incident_class), rows in groups.items():
        seen = tally(rows)
        if seen.runs >= DEMOTE_MIN_RUNS and (seen.rate or 0.0) < DEMOTE_RATE:
            status = STATUS_OFF
        elif allow_solo and seen.lower_bound() >= SOLO_LOWER_BOUND:
            status = STATUS_SOLO
        else:
            status = STATUS_REVIEWED
        lines.append({
            "model": model,
            "incidentClass": incident_class,
            "example": rows[0].get("plan_reason") or "",
            "runs": len(rows),
            "scoredRuns": seen.runs,
            "held": round(seen.held, 1),
            "status": status,
            "lastRunAt": rows[0].get("created_at"),
            "saved": round(sum(r["baseline_cost"] - r["actual_cost"] for r in rows), 4),
        })
    lines.sort(key=lambda line: (-line["runs"], line["incidentClass"]))
    return lines


def public_run(run: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": run["id"],
        "incidentId": run.get("incident_id"),
        "createdAt": run.get("created_at"),
        "incidentClass": run.get("incident_class"),
        "mode": run.get("plan_mode"),
        "audit": bool(run.get("audit")),
        "cheapModel": run.get("cheap_model"),
        "strongModel": run.get("strong_model"),
        "reason": run.get("plan_reason"),
        "handoffReason": run.get("handoff_reason"),
        "gatherSteps": run.get("gather_steps") or 0,
        "concludeSteps": run.get("conclude_steps") or 0,
        "strongToolCalls": run.get("strong_tool_calls") or 0,
        "concludedBy": run.get("concluded_by"),
        "verdict": run.get("verdict"),
        "verdictNote": run.get("verdict_note"),
        "actualCost": run.get("actual_cost") or 0.0,
        "baselineCost": run.get("baseline_cost") or 0.0,
        "feedback": run.get("feedback"),
    }
