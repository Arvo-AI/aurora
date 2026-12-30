"""Finding service names in free text.

The service map (Memgraph) knows services by name. An alert, a past incident
or a memory entry is tied to a service when its text names it.
"""

from __future__ import annotations

import re
from functools import cached_property
from typing import Any, Dict, Iterable, List

# A name that is also an everyday word says nothing about which service a text
# is about.
_GENERIC_NAMES = frozenset({
    "api", "app", "web", "db", "data", "default", "main", "dev", "test", "prod",
    "production", "staging", "server", "service", "system", "cluster", "node",
    "kubernetes", "internal", "public", "private", "backend", "frontend",
})
_MIN_NAME_CHARS = 4
# A text that names this many services is about the whole estate (an
# infrastructure overview), not about any one of them.
MAX_SERVICES_PER_ENTRY = 25
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A link says where something is shown (a dashboard, a console, a runbook page), not what
# the text is about: every Grafana alert carries links to Grafana. A link ends at a space,
# a quote, a bracket or a backslash, so in a payload kept as JSON text it takes no other field.
_LINK_REST = re.compile(r"[^\s\"'<>|\\]*")
_SCHEME_CHARS = 32
_PAGE_SCHEMES = ("http", "https")


def name_shaped(name: Any) -> bool:
    """Whether ``name`` is one word of letters, digits, dots, dashes and underscores.

    Such a name can be shown in a prompt as it is: it holds no sentence.
    """
    return isinstance(name, str) and _TOKEN.fullmatch(name.strip()) is not None


def usable_name(name: Any) -> bool:
    """Whether a service name can be looked for in free text."""
    if not name_shaped(name):
        return False
    lowered = name.strip().lower()
    return len(lowered) >= _MIN_NAME_CHARS and lowered not in _GENERIC_NAMES and not lowered.isdigit()


def without_links(text: str) -> str:
    """``text`` with every ``http(s)://...`` link replaced by a space.

    Found by searching for ``://`` and walking out from it, so the time taken
    grows with the length of the text and no faster.
    """
    parts: List[str] = []
    done = 0
    while (at := text.find("://", done)) >= 0:
        start = at
        while start > max(done, at - _SCHEME_CHARS) and (text[start - 1].isalnum() or text[start - 1] in "+.-"):
            start -= 1
        if not text[start:at].lower().endswith(_PAGE_SCHEMES):
            # A connection string (postgres://payments-db:5432) names what failed
            parts.append(text[done:at + 3])
            done = at + 3
            continue
        parts += [text[done:start], " "]
        done = _LINK_REST.match(text, at + 3).end()
    return "".join(parts) + text[done:] if parts else text


class NameIndex(Dict[str, str]):
    """``{lowercased name: name}``, and the pattern that finds any of the names in a text."""

    @cached_property
    def pattern(self) -> "re.Pattern[str]":
        # Longest first: at one place in the text the longest name wins
        names = sorted(self, key=lambda name: (-len(name), name))
        return re.compile("(?<![a-z0-9])(?:" + "|".join(map(re.escape, names)) + ")(?![a-z0-9])")


def name_index(names: Iterable[Any]) -> NameIndex:
    """The names that can be matched, ready for ``match_services``."""
    return NameIndex((n.strip().lower(), n.strip()) for n in names if usable_name(n))


def match_services(text: str, index: NameIndex) -> List[str]:
    """Service names that appear in ``text``, in order of first appearance.

    A name matches a whole word or a run of its segments, so ``checkout-api``
    is found in the pod name ``checkout-api-7d9f8b6c5-x2x9k``. At one place
    the longest name wins: a service called ``checkout`` is not also matched
    there. A name inside a link is not a mention of the service.
    """
    if not text or not index:
        return []
    found: Dict[str, None] = {}
    # A long text repeats its words: each distinct one is looked at once
    for token in dict.fromkeys(_TOKEN.findall(without_links(text).lower())):
        if token in index:
            found[index[token]] = None
        elif not token.isalnum():
            found.update((index[name], None) for name in index.pattern.findall(token))
    return list(found)
