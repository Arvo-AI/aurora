"""Texts people send to Aurora's number (Linq webhook).

No login reaches this route: it is trusted only when Linq's signature on the
exact body checks out. What a text can do is small on purpose:

- confirm a number that was added in Settings (the code shown to its owner),
- switch its own number off (STOP) and back on (START),
- ask Aurora a question, answered as the member who owns the number, with that
  member's role,
- say YES to the one change Aurora just asked about (utils.auth.waiting_yes).

A number nobody added gets at most one
pointer to Settings a day, and nothing else.
"""
import json
import logging
import re
from datetime import datetime
from typing import Optional

from flask import Blueprint, jsonify, request

from utils.auth import waiting_yes
from utils.notifications import person_alerts, text_recipients as recipients
from utils.notifications.text_service import (
    CONFIRMED_TEXT,
    PENDING_SENDER_TEXT,
    ROLE_REFUSED_TEXT,
    STILL_WORKING_TEXT,
    TEXTS_OFF_TEXT,
    TEXTS_ON_TEXT,
    UNKNOWN_SENDER_TEXT,
    inbound_message,
    is_opt_in,
    is_opt_out,
    mask_phone,
    send_text,
    verify_webhook,
)

logger = logging.getLogger(__name__)

text_inbound_bp = Blueprint('text_inbound', __name__)

_HOUR_SECONDS = 3600
_DAY_SECONDS = 86400
# A follow-up within this long continues the same conversation, as in a Slack DM
# (DM_FOLLOW_UP_WINDOW_MINUTES). Not longer: every run reads the whole conversation again.
_CONVERSATION_SECONDS = 2 * _HOUR_SECONDS
# Codes one phone may try in an hour, and how many wrong ones Aurora answers.
# Past the first it stops looking, past the second it stays silent.
MAX_CODE_TRIES_PER_HOUR = 10
MAX_WRONG_CODE_REPLIES_PER_HOUR = 3
# Questions one number may ask in a day. Each one starts a full Ask-mode run.
MAX_QUESTIONS_PER_DAY = 100
_TITLE_MAX_LENGTH = 60
# The six digits alone, or introduced as a code ("Code: 123456.", "my code is
# 123456"). A question that happens to hold a six-digit number ("what failed in
# build 123456?") is a question.
_CODE = re.compile(r"^\W*(?:(?:my|the)\W+)?(?:code\W+)?(?:is\W+)?(\d{6})\W*$", re.IGNORECASE)

WRONG_CODE_TEXT = "Aurora: that code is not right or has expired. Get a new one in Aurora under Settings, Account."
LIMIT_TEXT = (
    "Aurora: this number has reached its limit of %d questions a day. "
    "Ask again tomorrow, or in Aurora itself." % MAX_QUESTIONS_PER_DAY
)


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
    """Act on one inbound text: confirm a number, switch it off or on, or pass a question on."""
    phone, text = message["sender"], message["text"]
    sender = recipients.find_sender(phone)

    # A code is looked at first, whoever sends it: texting the code of a number
    # someone added is how that number is confirmed, and how it moves to them
    # when it was confirmed for someone else before.
    code = _CODE.match(text.strip())
    waiting = recipients.pending_for(phone) if (code or sender is None) else []
    if code and waiting:
        _confirm(waiting, phone, code.group(1))
        return

    if sender is None:
        # Said once a day: what this number is waiting for, or that it is not set up.
        if waiting:
            if recipients.claim_once("text_pending:" + phone, _DAY_SECONDS):
                send_text(phone, PENDING_SENDER_TEXT)
        elif recipients.claim_once("text_unknown:" + phone, _DAY_SECONDS):
            send_text(phone, UNKNOWN_SENDER_TEXT)
        return

    if message.get("opted_out") or is_opt_out(text):
        _switch_off(sender, phone)
        return
    if is_opt_in(text):
        if recipients.set_enabled(sender["id"], True):
            send_text(phone, TEXTS_ON_TEXT)
        return
    if not sender["is_enabled"]:
        # Texts to this number are switched off, so there is no way to answer.
        return
    _answer(sender, phone, text, message.get("chat_id") or "")


def _confirm(waiting: list, phone: str, code: str) -> None:
    """Confirm the pending row of *phone* that *code* belongs to."""
    # Counted before the code is looked at, so guessing stops being checked at
    # all after a few tries. Without the count nothing is confirmed.
    tries = recipients.count_within("text_code:" + phone)
    if tries is None or tries > MAX_CODE_TRIES_PER_HOUR:
        return
    now = datetime.now()
    match = next(
        (row for row in waiting
         if row.get("code") and row["code"] == code and row.get("code_expires_at") and row["code_expires_at"] > now),
        None,
    )
    if match and recipients.confirm(match["id"], phone):
        logger.info("[Text] Phone number %s confirmed", mask_phone(phone))
        send_text(phone, CONFIRMED_TEXT)
        return
    # The code can only arrive from the phone it belongs to, so a wrong one is a
    # mistake, not an attack. It is answered a few times an hour.
    if tries <= MAX_WRONG_CODE_REPLIES_PER_HOUR:
        send_text(phone, WRONG_CODE_TEXT)


def _switch_off(sender: dict, phone: str) -> None:
    """STOP: no more texts to this number until START or the switch in Settings."""
    was_on = sender["is_enabled"]
    recipients.set_enabled(sender["id"], False)
    logger.info("[Text] Phone number %s switched off by text", mask_phone(phone))
    session_id = recipients.recall(_session_key(sender, phone))
    if session_id:
        waiting_yes.heard(sender["user_id"], session_id, phone, "no")  # a change that waits is dropped too
    # One confirmation. Linq refuses it when it has already blocked the number itself.
    if was_on:
        send_text(phone, TEXTS_OFF_TEXT)


def _session_key(sender: dict, phone: str) -> str:
    """Per member as well as per phone: a number that changes hands starts a new conversation."""
    return "text_session:%s:%s" % (sender["user_id"], phone)


def _answer(sender: dict, phone: str, text: str, chat_id: str) -> None:
    """A question from a confirmed number: asked as its owner, when their role allows it."""
    person_alerts.answered(sender["org_id"], sender["user_id"])
    refusal = _refusal(sender)
    if refusal:
        person_alerts.refused(sender["user_id"])
        if recipients.claim_once("text_refused:" + phone, _HOUR_SECONDS):
            send_text(phone, refusal)
        return
    session_id = recipients.recall(_session_key(sender, phone))
    # An alert that came after Aurora's question asks for a reply too: that "yes" may be meant for it.
    if session_id and recipients.recall(recipients.notice_key(sender, phone)):
        again = waiting_yes.ask_again(sender["user_id"], session_id, phone, text)
        if again:
            send_text(phone, again)
            return
    # A YES is for the next turn to run, and is not a question that counts.
    approved = session_id and waiting_yes.heard(sender["user_id"], session_id, phone, text)
    asked = recipients.count_within("text_ask:" + phone, _DAY_SECONDS)
    if not approved and (asked is None or asked > MAX_QUESTIONS_PER_DAY):
        # Said once, on the first text past the limit.
        if asked == MAX_QUESTIONS_PER_DAY + 1:
            send_text(phone, LIMIT_TEXT)
        return
    _ask_aurora(sender, phone, text, chat_id, about_notice=not approved)


def _refusal(sender: dict) -> Optional[str]:
    """Why this member may not start a chat, in the words Slack uses, or None.

    The same switch as Slack and the chat page: editors and admins may, a
    viewer may when the organization's Access tab lets viewers ask.
    """
    from utils.auth.viewer_run import viewer_may_run

    if viewer_may_run(sender["user_id"], sender["org_id"]):
        return None
    return ROLE_REFUSED_TEXT


def _ask_aurora(sender: dict, phone: str, text: str, chat_id: str, about_notice: bool = True) -> None:
    """Hand a question to Aurora's chat as the member who owns the number; a change waits for their YES.

    One question at a time per conversation: a text that arrives while the one
    before it is being answered waits for that answer (text_turns), and the
    first to wait is told so.
    """
    from chat.background.task import create_background_chat_session
    from utils.notifications import text_turns

    user_id = sender["user_id"]
    trigger_metadata = {"source": "text", "phone": phone, "chat_id": chat_id}
    session_key = _session_key(sender, phone)
    session_id = recipients.recall(session_key)
    if not session_id:
        title = "Text: " + (text[:_TITLE_MAX_LENGTH] + "..." if len(text) > _TITLE_MAX_LENGTH else text)
        session_id = create_background_chat_session(
            user_id=user_id, title=title, trigger_metadata=trigger_metadata,
        )
    recipients.remember(session_key, session_id, _CONVERSATION_SECONDS)

    # What "this" is about: the notice this phone last got, said once. Under the heading
    # of Slack's thread context, which the memory rules know to be other people's words.
    # Not with a YES to a change: it stays for the question after it.
    notice_key = recipients.notice_key(sender, phone)
    notice = about_notice and recipients.recall(notice_key)
    if notice:
        recipients.remember(notice_key, "", 1)
        text = "\n".join(["--- Recent conversation context: the notice Aurora last texted this person ---",
                          re.sub("-{2,}", "-", notice), "--- End of context ---", text])
    text_turns.ask(session_id, user_id, phone, text, chat_id)
    if text_turns.kept_waiting(session_id):
        send_text(phone, STILL_WORKING_TEXT)
