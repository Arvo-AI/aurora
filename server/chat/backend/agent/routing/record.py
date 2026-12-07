"""What Aurora has seen a cheap model do, per kind of alert, and how to read it.

Pure functions over routing-run rows. No database, no clock.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

VERDICT_CONFIRMED = "confirmed"
VERDICT_REFINED = "refined"
VERDICT_OVERTURNED = "overturned"
VERDICTS = (VERDICT_CONFIRMED, VERDICT_REFINED, VERDICT_OVERTURNED)

FEEDBACK_RIGHT = "right"
FEEDBACK_WRONG = "wrong"

# The cheap model gave up or broke: it would not have concluded on its own.
# Hand-offs where the cheap model did not get to a conclusion. Running out of
# budget counts: the strong model then pays to read everything it collected,
# and the run costs more than it would have on the strong model alone.
FAILED_HANDOFFS = frozenset(
    {
        "repeated_tool_call", "tool_error_streak", "cheap_model_error", "cheap_empty_answer",
        "gather_step_budget", "gather_prompt_budget",
    }
)

# Only the most recent scored runs count, so a model update or a change in the
# customer's systems shows up in the record within weeks.
WINDOW = 30

# A pod of a Deployment: <name>-<replicaset hash>-<five characters>. The hash
# has a digit in practice; the last part may be all letters.
_POD = re.compile(r"-([a-z0-9]{8,10})-[a-z0-9]{5}\b")
_TOKEN = re.compile(r"[a-z0-9]+")
_CHAIN = re.compile(r"#(?:[-_.:%]*#)+")
# Tokens with a digit that name a thing, not an instance of it. Two alerts
# that differ in one of these are different failures.
_NAMES = frozenset(
    "ipv4 ipv6 http2 http3 h2 s3 ec2 k8s k3s oauth2 md5 sha1 sha256 x86 arm64 amd64 "
    "p50 p75 p90 p95 p99 p999 l4 l7 e2e i18n".split()
)
# An HTTP status after a word that says so: "HTTP 503", "status 401".
_STATUS = re.compile(r"\b(http|status|code|returned|returning)(\s+)([1-5]\d\d)\b")


def _has_digit(text: str) -> bool:
    return any(c.isdigit() for c in text)


def _mask_pod(match: re.Match) -> str:
    return "-#" if _has_digit(match.group(1)) else match.group(0)


def _mask(match: re.Match) -> str:
    """Replace a token that has a digit, unless it names a thing."""
    token = match.group(0)
    return "#" if _has_digit(token) and token not in _NAMES else token


# A severity or state tag in the title: the same alert escalating is the same kind of alert.
_TAG = re.compile(r"\[(?:critical|warning|high|medium|low|info|firing|resolved|alerting|ok)(?::#)?\]")


def incident_class(source: str | None, title: str | None) -> str:
    """Stable key for "alerts like this one".

    Pod hashes, ids, counts and durations are replaced, so
    ``worker-5c8d7f9b6-qw4rt crash looping (14 restarts)`` and the next
    worker pod's alert land in the same class.
    """
    source = (source or "unknown").strip().lower()
    text = _POD.sub(_mask_pod, (title or "").lower())
    kept: list[str] = []

    def keep(match: re.Match) -> str:
        kept.append(match.group(3))
        return f"{match.group(1)}{match.group(2)}\x00"

    text = _STATUS.sub(keep, text)
    text = _TOKEN.sub(_mask, text)
    text = _TAG.sub(" ", _CHAIN.sub("#", text))
    for code in kept:
        text = text.replace("\x00", code, 1)
    text = re.sub(r"\s+", " ", text).strip()
    return f"{source}:{text[:120] or 'untitled'}"


def run_score(row: Mapping[str, Any]) -> float | None:
    """How well the cheap model's own conclusion held up in one run.

    1 held, 0 did not, None when the run says nothing about it.
    """
    feedback = row.get("feedback")
    if row.get("concluded_by") == "cheap":
        if feedback == FEEDBACK_RIGHT:
            return 1.0
        if feedback == FEEDBACK_WRONG:
            return 0.0
        return None
    if row.get("handoff_reason") in FAILED_HANDOFFS:
        return 0.0
    verdict = row.get("verdict")
    # A person marked the final answer wrong, and the draft said the same
    # thing: the draft was wrong too.
    if feedback == FEEDBACK_WRONG and verdict in (VERDICT_CONFIRMED, VERDICT_REFINED):
        return 0.0
    if verdict == VERDICT_CONFIRMED:
        return 1.0
    if verdict == VERDICT_REFINED:
        return 0.5
    if verdict == VERDICT_OVERTURNED:
        return 0.0
    return None


@dataclass(frozen=True)
class Tally:
    held: float = 0.0
    runs: int = 0

    @property
    def missed(self) -> float:
        return self.runs - self.held

    @property
    def rate(self) -> float | None:
        return self.held / self.runs if self.runs else None

    def lower_bound(self, z: float = 1.2816) -> float:
        """One-sided 90% Wilson lower bound on the rate the conclusion holds."""
        if not self.runs:
            return 0.0
        n, p = self.runs, self.held / self.runs
        centre = p + z * z / (2 * n)
        margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
        return max(0.0, (centre - margin) / (1 + z * z / n))


def tally(rows: Iterable[Mapping[str, Any]], *, window: int = WINDOW) -> Tally:
    """Tally of the newest ``window`` scored rows. ``rows`` must be newest first."""
    held, runs = 0.0, 0
    for row in rows:
        score = run_score(row)
        if score is None:
            continue
        held += score
        runs += 1
        if runs >= window:
            break
    return Tally(held, runs)


def clean_streak(rows: Iterable[Mapping[str, Any]], *, window: int = WINDOW) -> int:
    """Scored runs since the cheap model's conclusion last failed outright.

    ``rows`` must be newest first. Equal to the number of scored runs in the
    window when none of them failed.
    """
    streak = 0
    for row in rows:
        score = run_score(row)
        if score is None:
            continue
        if score <= 0.0:
            break
        streak += 1
        if streak >= window:
            break
    return streak


@dataclass(frozen=True)
class ModelRecord:
    """One cheap model's record at three widths: this kind of alert, this alert source, the org."""

    model: str
    alert_class: Tally
    source: Tally
    org: Tally
    # Scored runs on this kind of alert since the last outright failure.
    clean_streak: int = 0


def model_record(
    rows: list[Mapping[str, Any]], model: str, *, incident_class_key: str, source: str
) -> ModelRecord:
    mine = [r for r in rows if r.get("cheap_model") == model]
    same_class = [r for r in mine if r.get("incident_class") == incident_class_key]
    return ModelRecord(
        model=model,
        clean_streak=clean_streak(same_class),
        alert_class=tally(same_class),
        source=tally(r for r in mine if r.get("source") == source),
        org=tally(mine),
    )
