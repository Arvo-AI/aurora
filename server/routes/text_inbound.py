"""Texts people send to Aurora's number (Linq webhook).

No login reaches this route: it is trusted only when Linq's signature on the
exact body checks out. What a text can do is small on purpose:

- confirm a number that was added in Settings (the code shown there),
- ask Aurora a question, answered in read-only (Ask) mode as the member who
  owns the number.

Nothing here changes infrastructure. A number nobody added gets at most one
pointer to Settings a day, and nothing else.
"""
import json
import logging
import re
from datetime import datetime

from flask import Blueprint, jsonify, request

from utils.notifications import text_recipients as recipients
from utils.notifications.text_service import (
    CONFIRMED_TEXT,
    PENDING_SENDER_TEXT,
    UNKNOWN_SENDER_TEXT,
    inbound_message,
    mask_phone,
    send_text,
    verify_webhook,
)

logger = logging.getLogger(__name__)

text_inbound_bp = Blueprint('text_inbound', __name__)

_DAY_SECONDS = 86400
# A follow-up within this long continues the same conversation.
_CONVERSATION_SECONDS = 1800
# Wrong codes from one phone that Aurora answers in an hour. Past that it stays silent.
MAX_WRONG_CODE_REPLIES_PER_HOUR = 3
_TITLE_MAX_LENGTH = 60
_CODE = re.compile(r"^\D*(\d{6})\D*$")

WRONG_CODE_TEXT = "Aurora: that code is not right or has expired. Get a new one in Aurora under Settings."


@text_inbound_bp.route('/text/inbound', methods=['POST'])
def inbound():
    raw = request.get_data()
    if not verify_webhook(request.headers, raw):
        return jsonify({"error": "invalid signature"}), 401
    try:
        event = json.loads(raw)
    except ValueError:
        return jsonify({"error": "invalid body"}), 400

    message = inbound_message(event)
    # Anything that is not an inbound text (delivery receipts, reactions) is acknowledged and ignored.
    # A delivery is handled once: webhook-id is part of what the signature covers, and a retry repeats it.
    if message and recipients.claim_once("text_event:" + request.headers.get("webhook-id", ""), _DAY_SECONDS):
        try:
            handle(message)
        except Exception:
            # Answer 200 anyway: a retry would only repeat the same failure.
            logger.exception("[Text] Could not handle an inbound text")
    return jsonify({"status": "ok"})


def handle(message: dict) -> None:
    """Act on one inbound text: confirm a number, or pass a question on."""
    phone, text = message["sender"], message["text"]
    sender = recipients.find_sender(phone)

    if sender is None:
        if recipients.claim_once("text_unknown:" + phone, _DAY_SECONDS):
            send_text(phone, UNKNOWN_SENDER_TEXT)
        return
    if not sender["is_verified"]:
        _confirm(sender, phone, text)
        return
    if not sender["is_enabled"]:
        # Texts to this number are switched off in Settings, so there is no way to answer.
        return
    _ask_aurora(sender, phone, text, message.get("chat_id") or "")


def _confirm(sender: dict, phone: str, text: str) -> None:
    """Confirm a pending number when the text carries its code."""
    match = _CODE.match(text.strip())
    if not match:
        # Not a code at all: say once a day what this number is waiting for.
        if recipients.claim_once("text_pending:" + phone, _DAY_SECONDS):
            send_text(phone, PENDING_SENDER_TEXT)
        return
    expires_at = sender.get("code_expires_at")
    good = bool(
        sender.get("code") and match.group(1) == sender["code"]
        and expires_at and expires_at > datetime.now()
    )
    if good and recipients.confirm(sender["id"]):
        logger.info("[Text] Phone number %s confirmed", mask_phone(phone))
        send_text(phone, CONFIRMED_TEXT)
        return
    # The code can only arrive from the phone it belongs to, so a wrong one is a
    # mistake, not an attack. It is answered a few times an hour, and not at all
    # when the count cannot be kept.
    wrong = recipients.count_within("text_code:" + phone)
    if wrong is not None and wrong <= MAX_WRONG_CODE_REPLIES_PER_HOUR:
        send_text(phone, WRONG_CODE_TEXT)


def _ask_aurora(sender: dict, phone: str, text: str, chat_id: str) -> None:
    """Hand a question to Aurora's chat, read-only, as the member who owns the number."""
    from chat.background.task import create_background_chat_session, run_background_chat

    user_id = sender["user_id"]
    trigger_metadata = {"source": "text", "phone": phone, "chat_id": chat_id}
    # Per member as well as per phone: a number that changes hands starts a new conversation.
    session_key = "text_session:%s:%s" % (user_id, phone)
    session_id = recipients.recall(session_key)
    if not session_id:
        title = "Text: " + (text[:_TITLE_MAX_LENGTH] + "..." if len(text) > _TITLE_MAX_LENGTH else text)
        session_id = create_background_chat_session(
            user_id=user_id, title=title, trigger_metadata=trigger_metadata,
        )
    recipients.remember(session_key, session_id, _CONVERSATION_SECONDS)

    run_background_chat.delay(
        user_id=user_id,
        session_id=session_id,
        initial_message=text,
        trigger_metadata=trigger_metadata,
        send_notifications=False,
        mode="ask",
    )
