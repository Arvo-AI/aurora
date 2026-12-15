"""Did the strong model's conclusion confirm the cheap model's draft?

One small call on the strong model after a reviewed run. It compares two short
texts; it does not investigate. The verdict decides when the cheap model stops
being reviewed, so the cheap model does not write it.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from .record import VERDICTS
from .signals import message_text

logger = logging.getLogger(__name__)

_MAX_CHARS = 8000
# A report states its conclusion at the start or the end, so a long one loses
# its middle.
_HEAD_CHARS = 3000

_PROMPT = """Two write-ups of the same production incident follow. DRAFT is a short hand-off note written first by one engineer: it names a root cause and the evidence, and is not expected to list fixes. FINAL is the full report written afterwards by a senior engineer who reviewed the same evidence.

Would someone acting on DRAFT alone have been right? Answer with one word on the first line:
confirmed  - FINAL names the same root cause and nothing DRAFT states is wrong. FINAL being longer, more certain, better evidenced, or adding remediation steps still counts as confirmed.
refined    - same root cause, but FINAL corrects a factual error in DRAFT, or adds a second cause without which the fix would be incomplete.
overturned - FINAL names a different root cause, or says DRAFT's cause is wrong or unproven.

Then one short sentence on the second line saying what differs, or "no difference".

<draft>
{draft}
</draft>

<final>
{final}
</final>"""

# The verdict has to open the reply. "Not confirmed." is not a verdict.
_WORD = re.compile(r"^[\W_]*(confirmed|refined|overturned)\b", re.IGNORECASE)


def _clip(text: str) -> str:
    if len(text) <= _MAX_CHARS:
        return text
    return f"{text[:_HEAD_CHARS]}\n[...]\n{text[-(_MAX_CHARS - _HEAD_CHARS):]}"


def parse_verdict(text: str) -> tuple[str | None, str]:
    lines = [line.strip() for line in (text or "").strip().splitlines() if line.strip()]
    if not lines:
        return None, ""
    match = _WORD.match(lines[0])
    if not match:
        return None, ""
    verdict = match.group(1).lower()
    note = lines[1][:300] if len(lines) > 1 else ""
    return (verdict if verdict in VERDICTS else None), note


def judge_draft(
    draft: str,
    final: str,
    *,
    invoke: Callable[[str], Any],
) -> tuple[str | None, str]:
    """Verdict and a one-line note. ``(None, "")`` when there is nothing to compare or the call fails."""
    draft, final = (draft or "").strip(), (final or "").strip()
    if not draft or not final:
        return None, ""
    try:
        response = invoke(_PROMPT.format(draft=_clip(draft), final=_clip(final)))
    except Exception as exc:
        logger.warning("[ModelRouting] verdict call failed: %s", exc)
        return None, ""
    return parse_verdict(message_text(getattr(response, "content", response)))
