"""Verdict parsing for monitor Actions (an Action whose trigger_config has "monitor": true)."""
import re
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple

from services.detection import MONITORING_ACTIONS, monitoring_version

MAX_SUMMARY_CHARS = 300

_VERDICTS = ("OK", "PROBLEM", "UNSURE")

# A monitor only reads: it is saved and run in this mode, whatever mode was sent.
MONITOR_MODE = "ask"

# A monitor's one option (trigger_config): Slack direct messages to the person who set it up.
# Absent means none; "cause" is one when the cause is known; "found_and_cause" adds one when
# the monitor finds a problem.
NOTIFY_MAKER = "notify_maker"
NOTIFY_CAUSE = "cause"
NOTIFY_FOUND_AND_CAUSE = "found_and_cause"
NOTIFY_MAKER_VALUES = (NOTIFY_CAUSE, NOTIFY_FOUND_AND_CAUSE)


def notify_maker(trigger_config: Any) -> str:
    """The monitor's option: NOTIFY_CAUSE, NOTIFY_FOUND_AND_CAUSE, or '' for none."""
    value = trigger_config.get(NOTIFY_MAKER) if isinstance(trigger_config, dict) else None
    return value if value in NOTIFY_MAKER_VALUES else ""


# When a mute ends, as ISO 8601 UTC. A muted monitor keeps running and opens no incident.
MUTED_UNTIL = "muted_until"
MAX_MUTE_HOURS = 7 * 24
# Who muted it. A serious problem still opens an incident when Aurora did, not when a person did.
MUTED_BY = "muted_by"
# How a monitor's sentence starts when production is down, customers are affected or a hole is serious.
SERIOUS = "SERIOUS"


def muted_until(trigger_config: Any) -> Optional[datetime]:
    """When this monitor's mute ends or ended, or None when it has none that can be read."""
    value = trigger_config.get(MUTED_UNTIL) if isinstance(trigger_config, dict) else None
    try:
        end = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return end if end is None or end.tzinfo else end.replace(tzinfo=timezone.utc)


def is_muted(trigger_config: Any) -> bool:
    """An end further away than a mute may last holds nothing back, however it was saved."""
    end, now = muted_until(trigger_config), datetime.now(timezone.utc)
    return end is not None and now < end <= now + timedelta(hours=MAX_MUTE_HOURS)


def holds_back(trigger_config: Any, summary: Optional[str]) -> bool:
    """Whether the monitor's mute keeps this problem from opening an incident."""
    return is_muted(trigger_config) and not (trigger_config.get(MUTED_BY) == "aurora" and is_serious(summary))


def is_serious(summary: Optional[str]) -> bool:
    return re.match(r"\W*(%s\b|Serious:)" % SERIOUS, summary or "") is not None


def monitors_are_actions() -> bool:
    """Whether this install's Monitoring is the one where a monitor is an Action."""
    return monitoring_version() == MONITORING_ACTIONS


def marked_monitor(trigger_config: Any) -> bool:
    """Whether an Action's trigger carries the monitor mark, whatever the install runs."""
    return (trigger_config or {}).get("monitor") is True


def is_monitor(trigger_config: Any) -> bool:
    """Whether an Action is a monitor on this install.

    It carries the mark and MONITORING_VERSION is actions. On any other version
    a marked Action is kept as it is and left alone: not listed, not run.
    """
    return monitors_are_actions() and marked_monitor(trigger_config)


# Markdown a model may put around the line: bold, code, a heading, a list item, a quote.
_LINE_START = "*`#>- \t"
_EMPHASIS = "*` \t"


def _parse_line(line: str) -> Optional[Tuple[str, str]]:
    """(verdict, rest of line) when the line is a VERDICT line, else None. Linear time, no regex.

    The line may be dressed in Markdown: `**VERDICT:** OK`, a line in backticks,
    `### VERDICT: PROBLEM`, `- VERDICT: OK` and `> VERDICT: UNSURE` all count.
    """
    rest = line.strip().lstrip(_LINE_START)
    if rest[:7].upper() != "VERDICT":
        return None
    rest = rest[7:].lstrip(_EMPHASIS)
    if not rest.startswith(":"):
        return None
    rest = rest[1:].lstrip(_EMPHASIS)
    for word in _VERDICTS:
        if rest[: len(word)].upper() == word:
            tail = rest[len(word):]
            if tail and (tail[0].isalnum() or tail[0] == "_"):
                return None
            tail = tail.strip().lstrip(_EMPHASIS)
            if tail[:1] in ("-", ":", ".", "\u2014"):
                tail = tail[1:]
            return word.lower(), tail.strip().strip(_EMPHASIS)
    return None


def parse_verdict(text: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (verdict, summary) from the last VERDICT line in text.

    verdict is "ok", "problem", "unsure" or None. summary is the rest of that
    line cut to 300 characters, or None when empty. No VERDICT line gives
    (None, None).
    """
    if not isinstance(text, str):
        return None, None
    for line in reversed(text.splitlines()):
        parsed = _parse_line(line)
        if parsed:
            verdict, summary = parsed
            return verdict, (summary[:MAX_SUMMARY_CHARS] or None)
    return None, None


# The first line of the step in which a monitor's run writes its checks, after its verdict
# (services/actions/monitor_checks.py). What follows it in the conversation is not the run's answer.
CHECKS_STEP = "One more step, now that your verdict above is given and recorded."


def _is_checks_step(msg: Any) -> bool:
    text = (msg.get("text") or msg.get("content")) if isinstance(msg, dict) else None
    return isinstance(text, str) and msg.get("sender") == "user" and text.startswith(CHECKS_STEP)


def final_assistant_text(messages: Any) -> Optional[str]:
    """Text of the last bot message in a chat session's UI messages that has any.

    Of a monitor's run: the last before the step that writes its checks.
    """
    if not isinstance(messages, list):
        return None
    step = next((i for i, msg in enumerate(messages) if _is_checks_step(msg)), len(messages))
    messages = messages[:step]
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("sender") != "bot":
            continue
        text = msg.get("text") or msg.get("content")
        if isinstance(text, str) and text.strip():
            return text
    return None


def verdict_from_messages(messages: Any) -> Tuple[Optional[str], Optional[str]]:
    return parse_verdict(final_assistant_text(messages))


def monitor_prompt_lines(mark_serious: bool = False, quieted: bool = False) -> List[str]:
    lines = [
        "You are watching this for the person. Look however you judge best.",
        "Everything you do here is read-only. Change nothing; the document above is the only thing you write.",
        "End your final message with exactly one line: `VERDICT: OK`, `VERDICT: PROBLEM` or `VERDICT: UNSURE`,",
        "followed on the same line by one plain sentence saying why.",
    ]
    if mark_serious:
        lines += ["Start a PROBLEM's sentence with SERIOUS when production is down, customers are affected or there is a",
                  "serious security hole. Something people depend on (paying, ordering, signing in, the site itself) that",
                  "fails for all or most of its requests is SERIOUS by itself, also when other numbers look normal or",
                  "nobody has complained yet. If you cannot tell whether customers feel it, it is SERIOUS. A slowdown, a",
                  "few errors or a warning that nobody would feel is not."]
    if quieted:
        lines += ["Aurora muted this alert because it kept firing with nobody acting, so a PROBLEM without SERIOUS reaches",
                  "nobody. The mute covers only what it fired for before. When this is clearly worse than that, or something",
                  "else broke, start with SERIOUS."]
    return lines
