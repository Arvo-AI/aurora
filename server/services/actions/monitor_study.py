"""The study a monitor does on its first run (trigger_config has "monitor": true and "study": true).

The first run looks at the thing properly, on the main model, and saves what it
learned in memory as "Monitor study: <name>". Every later run is handed that
text and starts from it.
"""
from typing import Any, List, Optional

from services.memory.queries import get_memory_content

# write_artifact saves under this category.
_CATEGORY = "artifact"


def wants_study(trigger_config: Any) -> bool:
    return (trigger_config or {}).get("study") is True


def study_title(name: str) -> str:
    return f"Monitor study: {name}"


def saved_study(user_id: str, name: str) -> Optional[str]:
    """The saved study's text, or None when this monitor has not been studied yet."""
    # strict: a failed read must not look like "never studied" and start a study.
    text = get_memory_content(user_id, _CATEGORY, study_title(name), strict=True)
    return (text or "").strip() or None


def first_run_lines(name: str) -> List[str]:
    return [
        "This is the first run of this monitor, and it is the study. Later runs are short only",
        "because this one is thorough, so take the time it needs.",
        "",
        "Look until you can answer these from what you saw, not from what you assume:",
        "- What the person means, what the thing is for, and what working means for the people who use it.",
        "- Where it lives, by exact name: accounts, regions, clusters, namespaces, workloads, databases,",
        "  buckets, queues, log groups, repositories. Read its code and configuration where you can reach them.",
        "- What it depends on, and what depends on it.",
        "- How it is used right now and what normal looks like: counts, rates, sizes, ages, with the time you saw them.",
        "- How it would fail, and how each failure would show in something you can read. Include the quiet ones:",
        "  still running but doing nothing, data that stopped arriving, a credential or permission that stopped",
        "  working, a dependency that refuses it.",
        "- What you could not read or verify, and what access would fix that.",
        "",
        f'Then save the study with write_artifact under exactly this title: "{study_title(name)}".',
        "Later runs are done by a smaller, faster model that is handed the person's sentence and this study,",
        "and nothing else you learned. Write it for that reader, in this order:",
        "1. Purpose: one or two sentences.",
        "2. Where it lives: the exact names.",
        "3. Normal today: the numbers, with the date. Pair every number with what would count as broken",
        '   for it, like "about 40 a minute; a problem if none for five minutes".',
        "4. Checks: the shortest list of read-only commands or tool calls that together say whether it is healthy.",
        "   For each: the exact call, what it returned today, and what answer would mean a problem.",
        "   List only calls you ran yourself in this run and saw work.",
        "5. Look further when: the signs that mean a run should stop trusting the checks and investigate.",
        "6. Blind spots: what could not be read, and what would fix it.",
        "Keep it short enough to read in full on every run.",
    ]


def later_run_lines(study: str) -> List[str]:
    return [
        "Aurora studied this when the monitor was set up. The study is between the lines below. Start from it.",
        "- Run its checks first, as written, together where you can. If every one gives its healthy answer and",
        '  nothing under "Look further when" applies, you are done: do not explore further.',
        "- If a check is off or cannot run, or something differs from what the study describes, investigate",
        "  freely until you know whether it is a real problem.",
        "- Anything the study does not describe, such as a new deploy, job, config change or service, is",
        "  unchecked. Look at what it touches before you say OK; do not leave it for the owner to confirm.",
        "",
        "----- study -----",
        study,
        "----- end of study -----",
    ]
