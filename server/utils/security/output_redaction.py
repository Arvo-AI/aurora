"""Output redaction: deterministic secret-scrubbing for tool call outputs.

Aurora runs in customer infrastructure, which means tool outputs routinely
contain real customer credentials: ``kubectl get secret -o yaml``, ``env``,
``aws sts get-session-token``, Confluence runbook pages, MCP tool responses.
Those credentials must not be (a) echoed back to the LLM provider on the
next turn, (b) persisted to the chat-history DB in raw form, or (c) exposed
via log shipping / backups / screenshots / support tickets.

Output redaction covers (a)-(c) by redacting tool-output strings at three
hooks: the ``with_completion_notification`` decorator (primary, feeds
WebSocket + LangGraph), ``ContextManager._redact_tool_messages``
(belt-and-suspenders before DB persistence), and ``Workflow._redact_for_ui``
(UI transcript stitched onto ``chat_sessions.messages``). Model-generated
assistant text is out of scope here; see the "do not echo secrets"
instruction in ``skills/core/security.md`` for that path.

Design notes
------------
* Patterns are a frozen translation of the Gitleaks v8.28.0 rule corpus;
  see ``_generated_patterns.py`` for the extraction provenance and the
  Go->Python regex transforms applied. The runtime has no TOML or
  parsing dependency.
* Scan hot path is: size-cap -> already-redacted short-circuit -> keyword
  prefilter -> regex -> entropy -> allowlist. Rules without a keyword hit
  skip the regex entirely, which matches how Gitleaks itself gets its
  throughput.
* ``redact()`` is idempotent: ``[REDACTED:<rule>]`` placeholders contain no
  rule keywords, so re-scanning already-redacted text is a near-no-op.
* Inputs larger than ``MAX_SCAN_CHARS`` are truncated before scanning to
  bound worst-case regex runtime on pathological inputs; a small overlap
  window is scanned past the cut so secrets that straddle it are caught.
* Fail-open: on any unexpected exception the original text is returned and
  a warning is logged. A redaction bug must not break a chat session.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, replace

from utils.security._generated_patterns import (
    GLOBAL_ALLOWLIST_REGEXES,
    GLOBAL_STOPWORDS,
    RULES,
    Rule,
)

logger = logging.getLogger(__name__)

# Rules of our own. ``_generated_patterns`` is a frozen upstream snapshot.
# The first lookahead is bounded: a prefix can repeat, and each one would read the rest.
_AURORA_RULES = (
    Rule(
        id="aurora-token",
        regex=re.compile(r"(aurora_(?:mcp|cli|kubectl)_(?=[a-z_-]{0,64}[A-Z0-9])[A-Za-z0-9_-]{20,})"),
        keywords=("aurora_mcp_", "aurora_cli_", "aurora_kubectl_"),
        entropy_min=3.0,
        allowlist=(),
        stopwords=(),
    ),
    # A digit, or a capital right after a small letter, is required so prose
    # ("bearer authentication-configuration") stays.
    Rule(
        id="bearer-token",
        regex=re.compile(r"\b(?i:bearer)[ \t]+(?=[A-Za-z._~+/=-]*(?:[0-9]|[a-z][A-Z]))([A-Za-z0-9._~+/=-]{20,})"),
        keywords=("bearer",),
        entropy_min=3.0,
        allowlist=(),
        stopwords=(),
    ),
)

_REDACTION_FMT = "[REDACTED:{rule_id}]"
_REDACTION_SCAN = re.compile(r"\[REDACTED:[a-z0-9][a-z0-9-]{0,64}\]")

# Upstream callers (e.g. ``send_tool_completion``) already cap tool output at
# ~10 KB for the WebSocket path, but the redaction pass also runs in the
# decorator site before that cap is applied, and ``cap_tool_output``
# (``chat/backend/agent/utils/tool_output_cap.py``) ships raw tool output
# up to ``MAX_SUMMARIZATION_INPUT_CHARS`` (400 KB) to a summarization LLM
# as-is. The scan cap must exceed that threshold or secrets in the
# 256KB-400KB tail leak to the summarization model before Hook 2 ever
# runs. Bound at 512 KB (comfortably above the 400 KB summarization cap
# plus any small headroom) so worst-case regex runtime stays linear in a
# small constant even if a caller forgets to truncate. Values above the
# cap are scanned up to the cap; content beyond it is passed through
# unmodified. Measured in code points (Python ``len``), not bytes; for
# UTF-8 that is within a 4x factor of bytes, which is fine for a coarse
# runtime bound.
MAX_SCAN_CHARS = 512 * 1024
# Extra chars scanned past ``MAX_SCAN_CHARS`` so a credential whose body
# straddles the cut is still caught. 512 comfortably exceeds the longest
# shipped rule capture (AWS session tokens, JWTs, long PEM lines).
_SCAN_OVERLAP_CHARS = 512
# ``redact_end`` scans this much before the end it keeps. Wider than the
# overlap above because that end is sent on: a private key block (3,300
# characters for RSA 4096, about 12,700 for RSA 16384) that starts before the
# cut must be seen from its first line to be recognised.
_END_OVERLAP_CHARS = 16 * 1024


@dataclass(frozen=True)
class Finding:
    """A single redaction hit. ``value_hash`` is a truncated sha256 of the
    captured value; the raw value is never stored or logged.
    """
    rule_id: str
    start: int
    end: int
    value_hash: str


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _looks_random(value: str, rule: Rule) -> bool:
    """Whether *value* is random enough for *rule*.

    Our rules also read it 20 characters at a time, the shortest token they
    know, so plain text stuck to a token does not water it down. The pieces
    overlap, so a token lies mostly inside one of them wherever it starts.
    """
    pieces = [value]
    if rule in _AURORA_RULES:
        pieces += (value[i : i + 20] for i in range(0, len(value), 10))
    return any(_shannon_entropy(piece) >= rule.entropy_min for piece in pieces)


def _capture(match: re.Match[str]) -> tuple[str, int, int]:
    """Return (value, start, end) for the most specific capture.

    Gitleaks rules often wrap the secret in capture group 1 with surrounding
    boundary assertions; a few omit the group entirely and rely on the full
    match. Walk the groups in order and use the first non-empty one so the
    redaction spans only the secret, not its delimiters.
    """
    for i in range(1, (match.lastindex or 0) + 1):
        value = match.group(i)
        if value:
            return value, match.start(i), match.end(i)
    return match.group(0), match.start(), match.end()


def _is_allowed(value: str, line: str, rule: Rule) -> bool:
    lowered = value.lower()
    # Gitleaks semantics: stopwords are substring-in-secret checks, not exact.
    for sw in rule.stopwords:
        if sw in lowered:
            return True
    for sw in GLOBAL_STOPWORDS:
        if sw in lowered:
            return True
    for target, pattern in rule.allowlist:
        haystack = line if target == "line" else value
        if pattern.search(haystack):
            return True
    for pattern in GLOBAL_ALLOWLIST_REGEXES:
        if pattern.search(value):
            return True
    return False


def _line_for(text: str, start: int, end: int) -> str:
    lo = text.rfind("\n", 0, start) + 1
    hi = text.find("\n", end)
    return text[lo:] if hi == -1 else text[lo:hi]


def _scan_unsafe(text: str) -> list[Finding]:
    lowered = text.lower()
    seen: set[tuple[int, int]] = set()
    findings: list[Finding] = []
    for rule in (*RULES, *_AURORA_RULES):
        if rule.keywords and not any(k in lowered for k in rule.keywords):
            continue
        for match in rule.regex.finditer(text):
            value, start, end = _capture(match)
            span = (start, end)
            if span in seen:
                continue
            if rule.entropy_min and not _looks_random(value, rule):
                continue
            # The exemptions look anywhere in the value, so text stuck to one of
            # our tokens could claim one. Those rules carry their own limits.
            if rule not in _AURORA_RULES and _is_allowed(value, _line_for(text, start, end), rule):
                continue
            seen.add(span)
            findings.append(Finding(
                rule_id=rule.id,
                start=start,
                end=end,
                value_hash=hashlib.sha256(value.encode("utf-8")).hexdigest()[:16],
            ))
    findings.sort(key=lambda f: (f.start, f.end))
    return findings


def scan(text: str) -> list[Finding]:
    """Return non-overlapping findings sorted by position. Never raises."""
    if not text:
        return []
    try:
        # Short-circuit on text that is already fully redacted. A placeholder
        # contains no rule keyword, so the prefilter would eliminate every
        # rule anyway, but this avoids the ``text.lower()`` alloc in the hot
        # Hook 2/3 path where inputs are typically post-Hook-1.
        if _is_fully_redacted(text):
            return []
        # Bound worst-case regex runtime on pathological inputs. An overlap
        # window past the cap catches credentials whose body straddles the
        # cut; only bytes beyond ``MAX_SCAN_CHARS + _SCAN_OVERLAP_CHARS``
        # are left unscanned.
        cap = MAX_SCAN_CHARS + _SCAN_OVERLAP_CHARS
        scan_text = text if len(text) <= cap else text[:cap]
        return _drop_overlaps(_scan_unsafe(scan_text))
    except Exception:
        logger.warning("output_redaction.scan failed; returning empty", exc_info=True)
        return []


def _drop_overlaps(findings: list[Finding]) -> list[Finding]:
    """Join findings that overlap, so a short match never uncovers part of a longer one."""
    result: list[Finding] = []
    for f in findings:
        if result and f.start < result[-1].end:
            if f.end > result[-1].end:
                result[-1] = replace(f, start=result[-1].start)
            continue
        result.append(f)
    return result


def redact(text: str) -> tuple[str, list[Finding]]:
    """Redact detected secrets in ``text``.

    Returns ``(redacted_text, findings)``. Findings cover non-overlapping
    spans in left-to-right order; substitution is applied in one forward
    pass. On any error the input is returned unchanged with an empty
    finding list (fail-open). Inputs larger than ``MAX_SCAN_CHARS`` are
    scanned up to ``MAX_SCAN_CHARS + _SCAN_OVERLAP_CHARS`` (the overlap
    catches credentials that straddle the cut); content beyond that point
    is passed through unmodified.
    """
    if not text:
        return text, []
    try:
        if _is_fully_redacted(text):
            return text, []
        cap = MAX_SCAN_CHARS + _SCAN_OVERLAP_CHARS
        if len(text) > cap:
            head, tail = text[:cap], text[cap:]
        else:
            head, tail = text, ""
        findings = _scan_unsafe(head)
        if not findings:
            return text, []
        kept = _drop_overlaps(findings)
        return _substitute(head, kept) + tail, kept
    except Exception:
        logger.warning("output_redaction.redact failed; passing through", exc_info=True)
        return text, []


def _substitute(text: str, findings: list[Finding], start: int = 0) -> str:
    """``text[start:]`` with each finding replaced; one lying across ``start`` is replaced whole."""
    parts: list[str] = []
    cursor = start
    for f in findings:
        if f.end <= start:
            continue
        parts.append(text[cursor:f.start])
        parts.append(_REDACTION_FMT.format(rule_id=f.rule_id))
        cursor = f.end
    parts.append(text[cursor:])
    return "".join(parts)


def redact_end(text: str, keep: int) -> str:
    """The last ``keep`` characters of ``text``, redacted.

    ``redact`` leaves everything past ``MAX_SCAN_CHARS`` as it is, so a caller
    that keeps the end of a longer text scans that end here. The 16,384
    characters before it are scanned with it, so a credential lying across
    the cut, a private key block included, is recognised and replaced whole. Raises instead of returning text it
    could not scan: the caller decides what to send then.
    """
    if keep <= 0 or not text:
        return ""
    if keep > MAX_SCAN_CHARS:
        raise ValueError("redact_end keeps at most MAX_SCAN_CHARS characters")
    window = text[-(keep + _END_OVERLAP_CHARS):]
    return _substitute(window, _drop_overlaps(_scan_unsafe(window)), max(0, len(window) - keep))


def already_redacted(text: str) -> bool:
    """True iff ``text`` contains any redaction placeholder."""
    return bool(_REDACTION_SCAN.search(text or ""))


def _is_fully_redacted(text: str) -> bool:
    """Heuristic fast-path: text has at least one placeholder and no obvious
    secret-looking content outside the placeholders. We approximate "outside"
    by stripping placeholders and checking for any remaining alnum /
    url-safe run long enough to plausibly carry a secret.

    Threshold rationale: the shortest capture lengths in the shipped ruleset
    are 14 chars (``sumologic-access-id``: ``su[a-zA-Z0-9]{12}``) and
    16 chars (``confluent-access-token``). Using 14 keeps those rules in the
    scan path when a new secret is appended to a post-Hook-1 transcript.
    A handful of rules match shorter values (e.g. ``slack-legacy-*`` 8-char
    tails) and would still short-circuit here -- an accepted recall tradeoff
    in exchange for the hot-path speedup on the dominant case of fully
    redacted inputs. When in doubt return False and let the full scanner
    decide.

    The character class intentionally includes ``.`` so a dotted JWT-shaped
    payload (``eyJ...``) whose individual base64url segments are each under
    the 14-char threshold still trips the fast-path and forces a full scan.
    """
    if not _REDACTION_SCAN.search(text):
        return False
    stripped = _REDACTION_SCAN.sub("", text)
    return not re.search(r"[A-Za-z0-9_.~\-+/=]{14,}", stripped)
