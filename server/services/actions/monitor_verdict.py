"""Verdict parsing for monitor Actions (an Action whose trigger_config has "monitor": true)."""
import re
from typing import Any, List, Optional, Tuple

MAX_SUMMARY_CHARS = 300

_VERDICT_RE = re.compile(r"^\s*\**\s*VERDICT\s*:\s*(OK|PROBLEM|UNSURE)\b\s*\**\s*[-:.—]?\s*(.*)$", re.IGNORECASE)


def parse_verdict(text: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (verdict, summary) from the last VERDICT line in text.

    verdict is "ok", "problem", "unsure" or None. summary is the rest of that
    line cut to 300 characters, or None when empty. No VERDICT line gives
    (None, None).
    """
    if not isinstance(text, str):
        return None, None
    for line in reversed(text.splitlines()):
        m = _VERDICT_RE.match(line)
        if m:
            summary = m.group(2).strip().rstrip("*").strip()
            return m.group(1).lower(), (summary[:MAX_SUMMARY_CHARS] or None)
    return None, None


def final_assistant_text(messages: Any) -> Optional[str]:
    """Text of the last bot message in a chat session's UI messages that has any."""
    if not isinstance(messages, list):
        return None
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("sender") != "bot":
            continue
        text = msg.get("text") or msg.get("content")
        if isinstance(text, str) and text.strip():
            return text
    return None


def verdict_from_messages(messages: Any) -> Tuple[Optional[str], Optional[str]]:
    return parse_verdict(final_assistant_text(messages))


def monitor_prompt_lines() -> List[str]:
    return [
        "You are watching this for the person. Look however you judge best.",
        "Everything you do here is read-only. Change nothing.",
        "End your final message with exactly one line: `VERDICT: OK`, `VERDICT: PROBLEM` or `VERDICT: UNSURE`,",
        "followed on the same line by one plain sentence saying why.",
    ]
