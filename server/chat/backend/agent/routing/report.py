"""The org-facing view of routing: what it saved and what it has learned."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .policy import DEMOTE_MIN_RUNS, DEMOTE_RATE, may_conclude_alone
from .record import clean_streak, tally

STATUS_SOLO = "concludes_alone"
STATUS_REVIEWED = "strong_concludes"
STATUS_OFF = "strong_only"


def summarize(totals: Mapping[str, Any]) -> dict[str, Any]:
    """The period's totals (``store.org_totals``) as the panel shows them.

    ``saved`` is negative when routing cost more than the model RCA ran on
    before, which happens when the operator named a larger strong model.
    """
    actual, baseline = float(totals["actual_cost"]), float(totals["baseline_cost"])
    return {
        "runs": totals["runs"],
        "routedRuns": totals["routed_runs"],
        "actualCost": round(actual, 4),
        "baselineCost": round(baseline, 4),
        "saved": round(baseline - actual, 4),
        "savedPercent": round(100 * (baseline - actual) / baseline, 1) if baseline > 0 else 0.0,
        "reviewedDrafts": totals["reviewed"],
        "confirmedDrafts": totals["confirmed"],
        "refinedDrafts": totals["refined"],
        "overturnedDrafts": totals["overturned"],
        "soloRuns": totals["solo"],
        # The cheap model got stuck or failed and the strong model finished the run.
        "rescues": totals["rescues"],
    }


def learned(
    runs: Sequence[Mapping[str, Any]],
    *,
    allow_solo: bool = True,
    strong_severities: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """One line per (cheap model, kind of alert): its record and where it stands.

    The status follows the planner's rules, so a line never says "concludes
    alone" for an alert the planner would send to the strong model.
    """
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:  # newest first
        if run.get("cheap_model"):
            groups.setdefault((run["cheap_model"], run.get("incident_class") or ""), []).append(run)

    lines = []
    for (model, incident_class), rows in groups.items():
        seen = tally(rows)
        if seen.runs >= DEMOTE_MIN_RUNS and (seen.rate or 0.0) < DEMOTE_RATE:
            status = STATUS_OFF
        elif (
            allow_solo
            and (rows[0].get("severity") or "").lower() not in strong_severities
            and may_conclude_alone(seen, clean_streak(rows))
        ):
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
        "baselineModel": run.get("baseline_model") or run.get("strong_model"),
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
