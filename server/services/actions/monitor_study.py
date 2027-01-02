"""The study every monitor does on its first run.

The first run looks at the thing properly, on the main model, and saves what it
learned in memory under the monitor's own title (study_title). Every later run
is handed that text and starts from it.
"""
import hashlib
from typing import Any, Dict, List, Optional

from services.memory.queries import get_memory_content

# write_artifact saves under this category.
_CATEGORY = "artifact"


_TITLE = "Monitor study: %s "


def study_title(action: Dict[str, Any]) -> str:
    """The title this monitor's study is saved under: its id, and a mark of its instructions.

    The id, not the name: two monitors can have one name, and a name can be used again
    by a new monitor. Neither is handed a study written for something else.
    The mark is taken from the instructions, so a monitor whose instructions were
    changed has no study under its title and its next run studies again.
    """
    instructions = (action.get("instructions") or "").strip()
    mark = hashlib.sha256(instructions.encode("utf-8")).hexdigest()[:8]
    return _TITLE % action["id"] + mark


STUDY_REFUSAL = ("This is a monitor's own study. Only that monitor's study run writes it: change what the monitor "
                 "watches to have it studied again.")


def is_study_title(title: Any) -> bool:
    """Whether a title is a study's, or looks like one: whatever its case and spaces. saved_study reads the exact title only."""
    return " ".join(str(title or "").split()).casefold().startswith("monitor study:")


def study_refusal(*titles: Any) -> str:
    """Why this run may not write, rename or delete an artifact with one of *titles*, or "" when it may.

    A study is handed to every later run of its monitor, which may read more than the person in this chat. So only the
    run that studies the monitor writes it, and never through a person's chat. A part's is written by monitor_parts._make."""
    studies = [str(title).strip() for title in titles if is_study_title(title)]
    if not studies:
        return ""
    from utils.cloud.cloud_utils import get_state_context

    state = get_state_context()
    meta = getattr(state, "trigger_metadata", None) or {}
    studying = (getattr(state, "is_background", False) is True and getattr(state, "trigger_source", None) == "action"
                and meta.get("monitor_study") is True and bool(meta.get("action_id")))
    own = _TITLE % meta.get("action_id")
    return "" if studying and all(title.startswith(own) for title in studies) else STUDY_REFUSAL


def saved_study(user_id: str, action: Dict[str, Any]) -> Optional[str]:
    """The saved study's text, or None when this monitor, as it is now, has not been studied yet."""
    # strict: a failed read must not look like "never studied" and start a study.
    text = get_memory_content(user_id, _CATEGORY, study_title(action), strict=True)
    return (text or "").strip() or None


# What a study looks for, of one thing a person named and of a whole system alike.
_LOOK = [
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
]


def first_run_lines(action: Dict[str, Any], system: Optional[Dict[str, Any]] = None) -> List[str]:
    """*system*: set for a monitor Aurora made of a whole system, whose parts get monitors from this study."""
    if system is not None:
        return _system_lines(action, system)
    return [
        "This is the first run of this monitor, and it is the study. Later runs are short only",
        "because this one is thorough, so take the time it needs.",
        "",
        *_LOOK,
        "",
        f'Then save the study with write_artifact under exactly this title: "{study_title(action)}".',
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


def _system_lines(action: Dict[str, Any], system: Dict[str, Any]) -> List[str]:
    from services.actions.monitor_parts import MAX_PARTS

    return [
        "This is the first run of this monitor, and it is the study of a whole system. At the end of it you turn",
        "each part of the system into a monitor of its own, with its own checks. What you do not find here,",
        "nothing will watch, so take the time it needs.",
        "",
        "Where it runs: %s" % (system.get("account") or "not known"),
        "Why Aurora chose it: %s" % (system.get("why") or "nothing watched it"),
        "Start from the map of the infrastructure: read_memory(category='infrastructure', title='Infrastructure Context').",
        "",
        "First find its parts. A part is something that can break while the rest still works. Go through all of these:",
        "- each service or workload that does a job of its own",
        "- each data store, cache and queue",
        "- each thing people do with it from beginning to end, such as signing in or paying",
        "- each scheduled job, backups included",
        "- its certificates and domains, and the outside services it cannot work without",
        "For a security monitor the parts are the kinds of exposure instead: storage, networks, databases, identities",
        "and keys, and whether the audit logs are on.",
        "At most %d parts: put small ones that fail together in one, and begin with what hurts people most." % MAX_PARTS,
        "",
        "Then study every part in depth, and the system as a whole.",
        *_LOOK,
        "",
        f'Then save the study with write_artifact under exactly this title: "{study_title(action)}".',
        "Later runs are done by a smaller, faster model. The monitor of a part is handed that part's section and the",
        "System section, and nothing else you learned. Use exactly these headings. Any heading inside one of them, a part",
        "included, is level 3 (###), never ##:",
        "",
        "## System",
        "Purpose in one or two sentences. Where it lives: the exact names. What it depends on. Blind spots: what could",
        "not be read, and what would fix it.",
        "## Front door",
        "How to tell that the people who use the system get what they need: normal today, checks, look further when.",
        "## Part: <a short name, such as orders database>",
        "One such section for each part, which must make sense without the others:",
        "1. What it does and the exact names.",
        "2. Normal today: the numbers, with the date. Pair every number with what would count as broken for it.",
        "3. How it fails, the quiet ways included, and where each would show.",
        "4. Checks: the read-only commands or tool calls that together say whether it is healthy, one for each way of",
        "   failing that can be read. For each: the exact call, what it returned today, and what answer would mean",
        "   a problem. List only calls you ran yourself in this run and saw work.",
        "5. Look further when: the signs that mean a run should stop trusting the checks and investigate.",
        "Keep each section short enough to read in full on every run.",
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
