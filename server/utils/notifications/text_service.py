"""Text messages (iMessage / SMS) through Linq.

Aurora texts short incident notices to phone numbers that a member of the
organization added and confirmed, and reads what they text back. One provider
for the whole install, configured through environment variables like SMTP:

    LINQ_API_TOKEN       bearer token for the Linq API
    LINQ_PHONE_NUMBER    the number people text (shown in Settings)
    LINQ_WEBHOOK_SECRET  signing secret of the webhook subscription (whsec_...)

A text carries little on purpose: what it says travels through a third party
and lands on a lock screen. The detail stays behind the login on the incident
page, and every text links there.
"""

import base64
import hashlib
import hmac
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests

from utils.notifications.rca_note import extract_note_body, to_plain_text

logger = logging.getLogger(__name__)

_API_BASE = "https://api.linqapp.com/api/partner/v3"
_SEND_TIMEOUT_SECONDS = 10
_TYPING_TIMEOUT_SECONDS = 3
# Linq's webhooks follow the Standard Webhooks scheme: reject anything older.
_SIGNATURE_TOLERANCE_SECONDS = 300
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")

# A notice, link included. Long enough for the cause in a sentence or two; the
# report itself is behind the link.
MAX_TEXT_CHARS = 480
# An answer to a question. Aurora is asked for less (background_source_text.md);
# this is where one that runs long is cut. Linq takes 10,000 characters, a phone
# that falls back to SMS about 1,600.
MAX_REPLY_CHARS = 1600


def is_text_configured() -> bool:
    """Whether this install can send texts at all."""
    return bool(os.getenv("LINQ_API_TOKEN")) and bool(os.getenv("LINQ_PHONE_NUMBER"))


def aurora_number() -> str:
    """The number people text, in E.164, or '' when texting is not set up."""
    return normalize_phone(os.getenv("LINQ_PHONE_NUMBER", "")) or ""


def normalize_phone(raw: Any) -> Optional[str]:
    """*raw* in E.164 (+14155550123), or None when it is not a phone number.

    Ten digits with no country code are read as North American.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    has_plus = text.startswith("+")
    digits = re.sub(r"[\s\-().]", "", text[1:] if has_plus else text)
    if not digits.isdigit():
        return None
    if not has_plus:
        if len(digits) == 10:
            digits = "1" + digits
        elif not (len(digits) == 11 and digits.startswith("1")):
            return None
    candidate = "+" + digits
    return candidate if _E164.match(candidate) else None


def mask_phone(phone: Any) -> str:
    """A phone number safe for logs and for people who may not see it in full."""
    text = str(phone or "")
    if len(text) < 6:
        return "****"
    return text[:2] + "*" * (len(text) - 6) + text[-4:]


def loggable_trigger(trigger_metadata: Any) -> Any:
    """A background chat's trigger metadata as it may appear in a log line."""
    if not isinstance(trigger_metadata, dict) or "phone" not in trigger_metadata:
        return trigger_metadata
    return {**trigger_metadata, "phone": mask_phone(trigger_metadata.get("phone"))}


def send_text(to: str, body: str) -> bool:
    """Send *body* to *to*. True when Linq accepted it."""
    token = os.getenv("LINQ_API_TOKEN")
    if not token:
        logger.warning("[Text] Not sent: LINQ_API_TOKEN is not set")
        return False
    try:
        response = requests.post(
            _API_BASE + "/messages",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json={"to": [to], "message": {"parts": [{"type": "text", "value": body}]}},
            timeout=_SEND_TIMEOUT_SECONDS,
        )
    except requests.RequestException as error:
        logger.warning("[Text] Send to %s failed: %s", mask_phone(to), type(error).__name__)
        return False
    if response.status_code >= 300:
        # The body can echo the recipient and the text; the status is enough.
        logger.warning("[Text] Send to %s refused: HTTP %s", mask_phone(to), response.status_code)
        return False
    return True


def show_typing(chat_id: str) -> None:
    """The dots on the person's phone, for about 85 seconds. iMessage only, and a courtesy: never raises."""
    token = os.getenv("LINQ_API_TOKEN")
    if not token or not chat_id:
        return
    try:
        requests.post(
            "%s/chats/%s/typing" % (_API_BASE, quote(chat_id, safe="")),
            headers={"Authorization": "Bearer " + token}, timeout=_TYPING_TIMEOUT_SECONDS,
        )
    except requests.RequestException as error:
        logger.debug("[Text] Typing sign failed: %s", type(error).__name__)


def verify_webhook(headers: Any, raw_body: bytes, now: Optional[float] = None) -> bool:
    """Whether *raw_body* really came from Linq (Standard Webhooks signature).

    Fails closed: no secret configured, a stale timestamp or a bad signature
    all mean the request is not trusted.
    """
    secret = os.getenv("LINQ_WEBHOOK_SECRET", "")
    message_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    signatures = headers.get("webhook-signature", "")
    if not (secret and message_id and timestamp and signatures):
        return False
    try:
        sent_at = int(timestamp)
        # Strict: a secret with characters outside base64 is a wrong secret, not
        # a shorter one. Lenient decoding drops them and can leave an empty key.
        key = base64.b64decode(secret[6:] if secret.startswith("whsec_") else secret, validate=True)
    except (ValueError, TypeError):
        return False
    if not key:
        # "whsec_" alone: anyone can sign with an empty key.
        return False
    if abs((now if now is not None else time.time()) - sent_at) > _SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed = message_id.encode() + b"." + timestamp.encode() + b"." + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    # The header can carry several space-separated signatures (key rotation).
    for candidate in signatures.split():
        version, _, value = candidate.partition(",")
        # Compared as bytes: a header with non-ASCII characters is a mismatch, not an error.
        if version == "v1" and hmac.compare_digest(value.encode(), expected.encode()):
            return True
    return False


def inbound_message(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """{'event_id', 'sender', 'text', 'chat_id', 'opted_out'} for an inbound text, else None.

    Reads both payload versions Linq sends (2026-02-03 and 2025-01-01).
    'opted_out' is Linq saying this person asked for no more texts; only the
    newer payload carries it.
    """
    if not isinstance(event, dict) or event.get("event_type") != "message.received":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or data.get("direction", "inbound") != "inbound":
        return None
    handle = data.get("sender_handle")
    sender = (handle.get("handle") if isinstance(handle, dict) else None) or data.get("from")
    message = data.get("message")
    parts = data.get("parts") or (message.get("parts") if isinstance(message, dict) else None) or []
    text = " ".join(
        str(part.get("value", "")) for part in parts
        if isinstance(part, dict) and part.get("type") == "text"
    ).strip()
    chat = data.get("chat")
    chat_id = (chat.get("id") if isinstance(chat, dict) else None) or data.get("chat_id") or ""
    health = chat.get("health_status") if isinstance(chat, dict) else None
    opted_out = isinstance(health, dict) and health.get("status") == "OPTED_OUT"
    sender = normalize_phone(sender)
    if not sender or not text:
        return None
    return {
        "event_id": str(event.get("event_id") or ""),
        "sender": sender,
        "text": text,
        "chat_id": str(chat_id),
        "opted_out": opted_out,
    }


# The words Linq itself treats as "stop texting me", and the ones that undo it.
# Linq blocks its own sends after the first set; Aurora switches the number off
# too, so Settings shows what is true and the word is not answered as a question.
_OPT_OUT_WORDS = frozenset({"stop", "unsubscribe", "optout", "cancel", "end", "quit"})
_OPT_IN_WORDS = frozenset({"start", "optin", "unstop"})


def _whole_word(text: Any) -> str:
    """*text* when it is one bare word (or "opt out" / "opt-in"), lowercased, else ''."""
    word = re.sub(r"[\s\-]+", "", str(text or "").strip().strip(".!").lower())
    return word if word.isalpha() else ""


def is_opt_out(text: Any) -> bool:
    """Whether the whole message is a stop word. "please stop the deploy" is not."""
    return _whole_word(text) in _OPT_OUT_WORDS


def is_opt_in(text: Any) -> bool:
    return _whole_word(text) in _OPT_IN_WORDS


# ---------------------------------------------------------------------------
# What a text says
# ---------------------------------------------------------------------------

# The end of a sentence or of a line. The period of a list number ("2.") ends
# nothing: a text cut there arrived as "... restarted twice. 2."
_BREAK = re.compile(r"(?<![\s(]\d)(?<![\s(]\d\d)(?<!^\d)[.!?](?=\s)|(?=\n)")
# A line that only opens or closes a code block: "```bash". One with the code on it stays.
_FENCE = re.compile(r"\s*(?:[-*+]\s+|\d+[.)]\s+)?```[\w+-]*\s*$")
# One that opens a block with more behind it ("```kubectl get pods", closed on a later line).
_OPENING = re.compile(r"\s*```(?=[^`]*$)")
_CODE = re.compile(r"(?<!`)(`{1,3})([^`]+)\1")
_CODE_PLACE = re.compile(r"\x00(\d+)\x00")
_PLAIN_PUNCTUATION = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": "...", " ": " ",
})


def _plain(text: Any) -> str:
    """Markdown markers out, typographic punctuation made plain, whitespace collapsed.

    A text shows its characters as they are: asterisks and backticks would
    arrive as noise. Those inside a name or a comparison are not markers
    (orders_db, p95 > 200). Curly quotes and long dashes become their plain forms so
    a report written in English stays in the compact SMS character set when
    the provider falls back from iMessage.
    """
    cleaned = to_plain_text(str(text or ""), max_chars=None).translate(_PLAIN_PUNCTUATION)
    return " ".join(cleaned.split())


def _plain_but_code(line: str) -> str:
    """One line of an answer, with what stands in backticks as it was written.

    Read as markdown, "containers[0]" lost a citation and "__init__.py" its bold,
    and the command did not work. Only for texts, which show no markdown: where
    it is rendered, code kept whole could hold a link.
    """
    code: List[str] = []

    def set_aside(match: "re.Match") -> str:
        code.append(match.group(2).strip())
        return "\x00%d\x00" % (len(code) - 1)

    cleaned = _plain(_CODE.sub(set_aside, line.replace("\x00", "")))
    return _CODE_PLACE.sub(lambda match: code[int(match.group(1))], cleaned)


def reply_text(answer: Any, session_id: Any = None) -> str:
    """Aurora's chat answer as one text: plain, its lines kept, and cut to fit.

    An answer that had to be cut says where the rest is: its chat, *session_id*.
    """
    lines, in_code = [], False
    for line in str(answer or "").splitlines():
        if _FENCE.match(line):
            in_code = not in_code
        elif not in_code and _OPENING.match(line):
            in_code = True
            lines.append(_OPENING.sub("", line).rstrip())
        elif in_code and line.rstrip().endswith("```"):
            in_code = False
            lines.append(line.rstrip().rstrip("`").rstrip())
        else:
            lines.append(line.rstrip() if in_code else _plain_but_code(line))  # code is sent as it stands
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(text) <= MAX_REPLY_CHARS:
        return text
    link = _link("/chat?sessionId=%s" % session_id) if session_id else ""
    tail = "\n\nThe rest is in Aurora%s" % (":" + link if link else ".")
    return _cut(text, MAX_REPLY_CHARS - len(tail)) + tail


def _cut(text: str, limit: int) -> str:
    """*text* within *limit* characters, ending on a sentence or a line when one fits."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    head = text[:limit]
    stop = max((match.end() for match in _BREAK.finditer(head)), default=0)
    if stop > limit // 2:
        return head[:stop].rstrip()
    if limit <= 3:
        # No room for an ellipsis: the limit is the limit.
        return head
    return head[:limit - 3].rstrip() + "..."


def _link(path: str) -> str:
    """" <FRONTEND_URL><path>", or nothing when FRONTEND_URL is not set: a bare path opens nothing from a text."""
    base = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    return " %s%s" % (base, path) if base else ""


def _headline(incident: Dict[str, Any]) -> str:
    severity = _plain(incident.get("severity") or "unknown").upper()
    service = _plain(incident.get("service") or "")
    title = _plain(incident.get("alert_title") or "Incident")
    where = " on %s" % service if service and service.lower() != "unknown" else ""
    return "Aurora: %s incident%s: %s" % (severity, where, title)


def _summary_body(summary: Any) -> str:
    """What the investigation concluded: the report's root-cause paragraph.

    A text has room for one thing, and the cause is what a person on call
    wants first. It is the same paragraph Aurora posts back to the paging
    system; what happened and the rest are behind the link.
    """
    text = str(summary or "")
    cause, _impact = extract_note_body(text)
    # A report too short to have paragraphs is used whole.
    return _plain(cause or text)


def short_plain(text: Any, limit: int) -> str:
    """*text* as plain words within *limit* characters, ending on a sentence when one fits."""
    return _cut(_plain(text), limit)


# Where a sentence can stop early and still be true, and the small words it must not stop on.
_CLAUSE = re.compile(r"[,;](?= )| (?:so|but|because|since|which|where|while|after|when)(?= )| - ")
_DANGLING = re.compile(r"(?: (?:an?|the|this|its|of|to|in|on|at|by|for|from|with|and|or|is|are|was|were|has|have|that|who))+$", re.IGNORECASE)


def short_whole(text: Any, limit: int) -> str:
    """*text* as plain words within *limit* characters that end as a sentence, so another can follow.

    What stands in brackets goes first. Then it is cut after a sentence, else after a clause. Where neither fits, after a word,
    and "..." shows it.
    """
    text = _plain(text).rstrip(" ,;:-")
    end = "" if text[-1:] in ".!?" else "."
    if not text or len(text + end) <= limit:
        return text and text + end
    text = re.sub(r" \([^()]*\)", "", text).rstrip(" ,;:-")
    end = "" if text[-1:] in ".!?" else "."
    if len(text + end) <= limit:
        return text + end
    head = text[:limit - 1]
    stop = max((match.end() for match in _BREAK.finditer(text[:limit + 1]) if match.end() <= limit), default=0)
    if stop > limit // 2:
        return head[:stop].rstrip() if stop < limit else text[:stop]
    stop = max((match.start() for match in _CLAUSE.finditer(head)), default=0)
    if stop >= limit * 2 // 5:
        return head[:stop].rstrip(" ,;:-") + "."
    return _DANGLING.sub("", text[:limit - 3].rpartition(" ")[0] or text[:limit - 3]).rstrip(" ,;:-(") + "..."


def root_cause(summary: Any) -> str:
    """The report's root-cause paragraph, plain and whole."""
    return _summary_body(summary)


def short_cause(summary: Any, limit: int) -> str:
    """The report's root-cause paragraph, plain, within *limit* characters."""
    return _cut(_summary_body(summary), limit)


def _assemble(headline: str, middle: str, incident_id: Any) -> str:
    tail = _link("/incidents/%s" % incident_id)
    room = MAX_TEXT_CHARS - len(tail)
    head = _cut(headline, room)
    rest = _cut(middle, room - len(head) - 1) if middle else ""
    return (head + (" " + rest if rest else "")).rstrip() + tail


def investigation_completed_text(incident: Dict[str, Any]) -> str:
    """The cause Aurora found, cut to fit a text, with the link to the full report."""
    # A monitor's title ends with its summary sentence, so it may already end with a period.
    return _assemble(
        _headline(incident).rstrip(".") + ".", _summary_body(incident.get("aurora_summary")),
        incident.get("incident_id"),
    )


def alert_text(said: str, incident_id: Any = None) -> str:
    """What Aurora tells one person about an incident (or several, with no id), with the link to it."""
    return _assemble("Aurora: " + _plain(said), "", incident_id or "")


def confirm_instruction(code: str) -> str:
    """What Settings tells a person to do to confirm a number is theirs."""
    return "Text %s to %s from that phone." % (code, aurora_number() or "Aurora's number")


CONFIRMED_TEXT = (
    "Aurora: this number is confirmed. You will get incident texts here, "
    "and you can text me questions."
)
PENDING_SENDER_TEXT = (
    "Aurora: this number is waiting to be confirmed. Text me the 6-digit code "
    "shown in Aurora under Settings, Account."
)
UNKNOWN_SENDER_TEXT = (
    "Aurora: this number is not set up. Add it in Aurora under Settings, Account, "
    "then text the code shown there."
)
# START, not the switch in Settings: after a STOP Linq itself refuses texts to
# the number until the phone texts again.
TEXTS_OFF_TEXT = "Aurora: texts to this number are off. Text START to turn them back on."
TEXTS_ON_TEXT = "Aurora: texts to this number are back on."
STILL_WORKING_TEXT = "Still working on your last text. I'll answer this one right after."
STILL_LOOKING_TEXT = "Still looking into it."
# The same words Slack uses when a viewer's role may not start a chat.
ROLE_REFUSED_TEXT = "Starting a chat isn't enabled for your role. Ask an admin to turn it on."


def worth_a_look_text(candidate: Dict[str, Any]) -> str:
    """Dynamic alerting: a check that is not yet trusted has kept failing."""
    hours = float(candidate.get("hours_failing") or 0)
    lasted = "under an hour" if hours < 1 else "about %d hours" % round(hours)
    head = "Aurora: worth a look. My check %s on %s has been failing for %s." % (
        _plain(candidate.get("name")), _plain(candidate.get("asset")), lasted,
    )
    tail = _link("/checks")
    return _cut(head, MAX_TEXT_CHARS - len(tail)) + tail
