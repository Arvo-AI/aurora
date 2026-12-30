"""
Turn an RCA report (incidents.aurora_summary) into the short plain-text note
Aurora posts back onto the paging system's incident: the root-cause paragraph,
the impact paragraph when the report has one, up to three next steps (PagerDuty),
a link to the full investigation and a disclaimer. Shared by the PagerDuty note and incident.io update services.
"""

import re
from typing import Optional, Tuple

ROOT_CAUSE_MAX_CHARS = 1200
IMPACT_MAX_CHARS = 500
NEXT_STEPS_MAX = 3
# The prompt asks for steps under 200 characters; this catches the outliers without cutting them all.
NEXT_STEP_MAX_CHARS = 240
# Upper bound of a composed note: root cause + impact + next steps + labels, link and disclaimer
# (~2.7k with a long FRONTEND_URL). PagerDuty notes take ~16k UTF-8 characters and ServiceNow
# close_notes are cut at 4000, so the cap fits every consumer with room to spare.
NOTE_MAX_CHARS = 2800
MIN_SUMMARY_CHARS = 80

_CITATION_RE = re.compile(r"\[\d+(?:,\s*\d+)*\]")
# Fix-suggestion markers the summarizer puts on next steps ("Revert the change [S:4]")
_SUGGESTION_MARKER_RE = re.compile(r"\[S:\d+\]")
# The space a removed citation leaves before punctuation ("spiked [2].": "spiked .")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" ([.,;:!?])(?=\s|$)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
# `code`, on one line: what is in it is text as it stands, not markdown.
_CODE_RE = re.compile(r"(?<!`)(`{1,3})([^`\n]+)\1")
_CODE_PLACE_RE = re.compile(r"\x00(\d+)\x00")
_BOLD_RE = re.compile(r"\*\*((?:[^*\n]|\*(?!\*))+)\*\*|__([^_\n]+)__")
# A star glued to a word char is not emphasis (p95*2, 3*4 nodes); only a delimiter-bounded pair is
_STAR_ITALIC_RE = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+)(?<!\s)\*(?![\w*])")
_UNDERSCORE_ITALIC_RE = re.compile(r"(?<!\w)_(?!\s)([^_\n]+)(?<!\s)_(?!\w)")
_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+", re.MULTILINE)
_BULLET_RE = re.compile(r"^[ \t]*[*+][ \t]+", re.MULTILINE)
_RULE_RE = re.compile(r"^[-*_]{3,}$")
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s")
# Section headings. The summarizer is asked for three paragraphs (what happened,
# root cause, impact & timeline) followed by "## Ruled Out" / "## Not Checked" /
# "## Suggested Next Steps";
# models render the paragraph labels as "## X", "**X**" or bare "X" lines, or not at all.
_MD_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.*)$")  # trailing " #" trimmed in code: keeps the match linear
_BOLD_LINE_RE = re.compile(r"^(?:\*\*|__)([^*_.|]{1,80}?)(?:\*\*|__):?$")
_KNOWN_TITLE_RE = re.compile(
    r"^(?:summary|what happened|root cause|impact|timeline|incident report|ruled out|not checked|"
    r"suggested next steps|next steps|recommendations|action items|proposed actions|remediation steps)\b",
    re.IGNORECASE,
)
# Prose stops at these; the next-steps section is read on its own by extract_next_steps
_NEXT_STEPS_HEADING_RE = re.compile(
    r"^(?:suggested next steps|next steps|recommendations|action items|proposed actions|remediation steps)\b",
    re.IGNORECASE,
)
_END_SECTION_RE = re.compile(r"^(?:ruled out|not checked)\b", re.IGNORECASE)
_ROOT_HEADING_RE = re.compile(r"root cause", re.IGNORECASE)
_IMPACT_HEADING_RE = re.compile(r"impact|timeline", re.IGNORECASE)
# Opening phrases the summarizer is told to use for the root-cause paragraph
_ROOT_CAUSE_RE = re.compile(r"^(?:the )?(?:root cause|most likely cause)\b|^evidence suggests\b", re.IGNORECASE)
MIN_PROSE_CHARS = 40
# The summarizer sometimes writes the section label inline ("Root Cause: the pool..."); the note
# adds its own label, so the inline one is dropped once the paragraph has been identified. Only a
# label followed by a separator matches: "Root cause undetermined ..." is prose and stays.
_INLINE_LABEL_RE = re.compile(
    r"^(?:summary|what happened|root cause|most likely cause|impact(?:\s*(?:&|and)\s*timeline)?|timeline)\s*[:\u2014\u2013-]\s+",
    re.IGNORECASE,
)


def truncate(text: str, limit: int = NOTE_MAX_CHARS) -> str:
    """Cut at the last space before limit; hard cut if that space is too early."""
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    if cut < min(200, limit // 2):
        cut = limit
    return text[:cut].rstrip() + "..."


def to_plain_text(text: str, max_chars: Optional[int] = NOTE_MAX_CHARS) -> str:
    """Strip markdown/citations to plain text; paragraphs stay separated by one blank line."""
    if not text:
        return ""
    code: list = []

    def set_aside(m: "re.Match") -> str:
        code.append(m.group(2).strip())
        return "\x00%d\x00" % (len(code) - 1)

    text = _CODE_RE.sub(set_aside, text.replace("\x00", "")).replace("`", "")
    text = _LINK_RE.sub(r"\1 (\2)", text)
    text = _CITATION_RE.sub("", text)
    text = _HEADING_RE.sub("", text)
    text = _BULLET_RE.sub("- ", text)
    text = _BOLD_RE.sub(lambda m: m.group(1) or m.group(2), text)
    text = _STAR_ITALIC_RE.sub(r"\1", text)
    text = _UNDERSCORE_ITALIC_RE.sub(r"\1", text)
    paragraphs = [_SPACE_BEFORE_PUNCT_RE.sub(r"\1", " ".join(p.split())) for p in re.split(r"\n\s*\n", text)]
    text = _CODE_PLACE_RE.sub(lambda m: code[int(m.group(1))], "\n\n".join(p for p in paragraphs if p))
    return truncate(text, max_chars) if max_chars else text


def heading_text(line: str) -> Optional[str]:
    """Lower-case title if the line is a section heading ("## X", "**X**", or a bare known title)."""
    m = _MD_HEADING_RE.match(line)
    if m:
        return m.group(1).rstrip(" \t#").strip("*_ :").lower()
    m = _BOLD_LINE_RE.match(line)
    if m:
        return m.group(1).strip(" :").lower()
    if len(line) <= 60 and "." not in line and _KNOWN_TITLE_RE.match(line):
        return line.strip(" :").lower()
    return None


def sections(summary: str) -> list:
    """[(heading, [prose paragraphs])] in document order; the first entry has heading "".

    Line-based so a heading directly followed by its paragraph (no blank line)
    still splits. Rules, list items, pipe-metadata lines and stubs shorter than
    MIN_PROSE_CHARS are dropped.
    """
    sections = [["", []]]
    buffer: list = []

    def flush() -> None:
        if not buffer:
            return
        first = buffer[0]
        raw = " ".join(buffer)
        buffer.clear()
        if _LIST_ITEM_RE.match(first) or raw.count(" | ") >= 2:
            return
        text = to_plain_text(raw, max_chars=None)
        if len(text) >= MIN_PROSE_CHARS:
            sections[-1][1].append(text)

    for line in summary.splitlines():
        line = line.strip()
        if not line or _RULE_RE.match(line):
            flush()
            continue
        heading = heading_text(line)
        if heading is not None:
            flush()
            sections.append([heading, []])
            continue
        buffer.append(line)
    flush()
    return [(heading, paragraphs) for heading, paragraphs in sections]


def _headed_parts(summary: str) -> Tuple[Optional[str], Optional[str], list]:
    """(root cause, impact, other prose paragraphs) read by section title; stops at
    "Ruled Out" / "Not Checked" / next-steps."""
    root: Optional[str] = None
    impact: Optional[str] = None
    narrative: list = []
    for heading, paragraphs in sections(summary):
        if _END_SECTION_RE.match(heading) or _NEXT_STEPS_HEADING_RE.match(heading):
            break
        first = paragraphs[0] if paragraphs else None
        if root is None and _ROOT_HEADING_RE.search(heading):
            root = first
        elif impact is None and _IMPACT_HEADING_RE.search(heading):
            impact = first
        else:
            narrative.extend(paragraphs)
    return root, impact, narrative


def _root_from_narrative(narrative: list) -> Tuple[Optional[str], Optional[str]]:
    """Unheaded report: the root-cause paragraph is the one opening with the
    summarizer's prescribed phrase (else the 2nd), impact the paragraph after it."""
    if not narrative:
        return None, None
    index = next((i for i, p in enumerate(narrative) if _ROOT_CAUSE_RE.match(p)), None)
    if index is None:
        index = 1 if len(narrative) >= 2 else 0
    impact = narrative[index + 1] if index + 1 < len(narrative) else None
    return narrative[index], impact


def extract_note_body(summary: Optional[str]) -> Tuple[str, str]:
    """(root cause, impact) paragraphs as plain text; impact may be "".

    Headed reports are read by section title; unheaded ones fall back to the
    summarizer's paragraph order. Nothing after "Ruled Out" / "Not Checked" /
    next-steps is used.
    """
    root, impact, narrative = _headed_parts(summary or "")
    if root is None:
        root, fallback_impact = _root_from_narrative(narrative)
        impact = impact if impact is not None else fallback_impact
    # Identification above relies on the opening phrase; only now drop an inline label.
    root = _INLINE_LABEL_RE.sub("", root or "")
    impact = _INLINE_LABEL_RE.sub("", impact or "")
    return truncate(root, ROOT_CAUSE_MAX_CHARS), truncate(impact, IMPACT_MAX_CHARS)


def extract_next_steps(summary: Optional[str]) -> list:
    """Up to NEXT_STEPS_MAX one-line steps from the report's next-steps section, as plain text.

    Each list item under the heading is one step, and an unmarked line after an item is
    that item wrapping. Without list items, each bare line is a step. [S:id] fix markers
    and citations are dropped. [] when the report has no such section.
    """
    raw: list = []
    in_section = False
    seen_item = False
    for line in (summary or "").splitlines():
        line = line.strip()
        heading = heading_text(line) if line else None
        if heading is not None:
            if in_section:
                break
            in_section = bool(_NEXT_STEPS_HEADING_RE.match(heading))
            continue
        if not in_section or not line or _RULE_RE.match(line):
            continue
        if _LIST_ITEM_RE.match(line):
            seen_item = True
            raw.append(re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line))
        elif seen_item and raw:
            raw[-1] += " " + line
        else:
            raw.append(line)
    steps = []
    for item in raw:
        step = to_plain_text(_SUGGESTION_MARKER_RE.sub("", item), max_chars=None)
        if step:
            steps.append(truncate(step, NEXT_STEP_MAX_CHARS))
        if len(steps) == NEXT_STEPS_MAX:
            break
    return steps


def _note_sections(root_cause: str, impact: str) -> list:
    """[(label, paragraph)] in note order; impact only when the report had one."""
    sections = [("Root cause", root_cause)]
    if impact:
        sections.append(("Impact", impact))
    return sections


def _investigation_url(incident_id: str, base_url: Optional[str]) -> str:
    """Link to the incident page, or "" when no frontend URL is configured."""
    base_url = (base_url or "").rstrip("/")
    return f"{base_url}/incidents/{incident_id}" if base_url else ""


def compose_note(
    root_cause: str,
    incident_id: str,
    impact: str = "",
    base_url: Optional[str] = None,
    next_steps: Optional[list] = None,
) -> str:
    """Plain-text note body (PagerDuty notes render no markup); base_url links the full investigation.

    Every part is held to its own cap here, so the note stays within NOTE_MAX_CHARS
    whatever the caller passes (the frontend URL is operator config, not input).
    """
    root_cause = truncate(root_cause or "", ROOT_CAUSE_MAX_CHARS)
    impact = truncate(impact or "", IMPACT_MAX_CHARS)
    steps = [truncate(step, NEXT_STEP_MAX_CHARS) for step in (next_steps or []) if step][:NEXT_STEPS_MAX]
    lines = ["Aurora RCA", ""]
    for label, body in _note_sections(root_cause, impact):
        lines += [label, body, ""]
    if steps:
        lines += ["Next steps", *(f"- {step}" for step in steps), ""]
    url = _investigation_url(incident_id, base_url)
    if url:
        lines += [f"Full investigation: {url}", ""]
    lines.append("Generated automatically by Aurora. Verify before acting.")
    return "\n".join(lines)


# A bare asterisk opens emphasis in markdown ("p95*2 nodes and 3*4 workers" italicises the
# middle); the look-alike operator renders the same and is inert. Backslash escapes are shown
# literally by incident.io, so they cannot be used; underscores inside identifiers render as-is.
_MD_INERT_STAR = "\u2217"


def _markdown_safe(text: str) -> str:
    """Body text that cannot open markdown emphasis."""
    return text.replace("*", _MD_INERT_STAR)


def compose_note_markdown(root_cause: str, incident_id: str, impact: str = "", base_url: Optional[str] = None) -> str:
    """Markdown note body for renderers that understand it (incident.io incident updates).

    Blocks are separated by blank lines because single newlines collapse into one paragraph.
    """
    lines = ["**Aurora RCA**", ""]
    for label, body in _note_sections(root_cause, impact):
        lines += [f"**{label}**", "", _markdown_safe(body), ""]
    url = _investigation_url(incident_id, base_url)
    if url:
        lines += [f"- [Open the full investigation]({url})", ""]
    lines.append("_Generated automatically by Aurora. Verify before acting._")
    return "\n".join(lines)
