"""The web chat's reply when the input check blocks a message."""

import asyncio
import logging

logger = logging.getLogger(__name__)


def was_guardrail_blocked(wf, state=None) -> bool:
    """True when the input check blocked this turn.

    The agent records the block on the workflow's last state, not on the state
    that was passed in, so read both. Every place that asks this question should
    call this, so none of them reads only one of the two.
    """
    if getattr(state, "guardrail_blocked", False):
        return True
    last = getattr(wf, "_last_state", None)
    return bool(last and wf._get_state_attr(last, "guardrail_blocked"))


async def say_guardrail_block(wf, state, websocket, user_id, send) -> None:
    """When the input check blocked the message, tell the person in the web chat
    and keep the reply in the chat, instead of ending the turn with no answer.

    Background chats (Slack, Google Chat, Teams, texts, actions) already get
    this from run_background_chat, which posts and saves its own reply, so only
    a real web chat connection is handled here.
    """
    from chat.background.background_websocket import BackgroundWebSocket

    if isinstance(websocket, BackgroundWebSocket):
        return
    if not was_guardrail_blocked(wf, state):
        return
    from chat.background.task import _GUARDRAIL_USER_MSG, _append_block_message

    session_id = getattr(state, "session_id", None)
    reply = {"type": "message", "data": {"text": _GUARDRAIL_USER_MSG, "is_chunk": False, "is_complete": True}}
    if session_id:
        reply["session_id"] = session_id
    if session_id and user_id:
        # Saved before the reply goes out: once the browser has it, the user can
        # send the next message, which must come after this one in the chat.
        saved = await asyncio.to_thread(_append_block_message, session_id, user_id, _GUARDRAIL_USER_MSG)
        if not saved:
            saved = await asyncio.to_thread(_append_block_message, session_id, user_id, _GUARDRAIL_USER_MSG)
        if not saved:
            # Still tell the person: a reply missing from History beats a silent turn.
            logger.error("[GuardrailBlock] Block reply not saved to session %s", session_id)
    try:
        await send(reply)
    except Exception:
        logger.exception("Could not send the guardrail block message for session %s", session_id)
