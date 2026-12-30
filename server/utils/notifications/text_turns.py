"""One question at a time per text conversation.

Texts from one person share a conversation for a while. A run loads the
conversation when it starts and saves all of it when it ends, so two runs at
once each save a conversation without the other's question, and the second
never sees the first one's answer. Questions therefore wait their turn: a text
that arrives while one is being answered is queued, and starts when that run
has saved its turn and sent its answer.

People text one thought in several messages. A run therefore answers every text
that waits when it starts, together (``gather``), and not one text per run.

A turn ends through ``done``: at the end of the task, and from the sweep for
dead workers when the task never got there. If neither happens the turn ends by
itself after the longest a run may take, and the next text starts the queue
again.

Without Redis there is nothing to queue in: the question starts at once, as
before.
"""

import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from utils.notifications import text_recipients as store

logger = logging.getLogger(__name__)

_WAITING = "text-turn:waiting:%s"   # the questions of a conversation, oldest first
_RUNNING = "text-turn:running:%s"   # the id of the turn being answered
_WORKING = "text-turn:working:%s"   # the turn whose run has started, and the texts it took
# Longer than any run, so a turn never ends under a run that is still going.
_GRACE_SECONDS = 300
# A run starts when nothing new has come for this long, and waits no longer than
# this in all for someone who keeps typing.
_PAUSE_SECONDS = 4
_LONGEST_WAIT_SECONDS = 20


def ask(session_id: str, user_id: str, phone: str, text: str, chat_id: str) -> None:
    """Queue a question on its conversation, and start it when nothing else is being answered there."""
    question = {"user_id": user_id, "phone": phone, "text": text, "chat_id": chat_id}
    client = store._redis()
    if client is None:
        _run(session_id, None, question)
        return
    key = _WAITING % session_id
    client.rpush(key, json.dumps(question))
    client.expire(key, 2 * _turn_seconds())
    _next(client, session_id)


def done(session_id: str, turn_id: Optional[str], lost: bool = False) -> None:
    """The turn *turn_id* is over: the next question of the conversation may start.

    Safe to call twice for one turn, and for a run that was not a turn: only
    the turn being answered is ended, and the queue is looked at either way.

    *lost*: the conversation's run is known to be dead (its worker was killed)
    and may not have recorded which turn it was. Whatever turn is being
    answered is then that run's, and it is ended.
    """
    client = store._redis()
    if client is None or not session_id:
        return
    if not lost and turn_id and _working(session_id).get("turn") == turn_id:
        client.delete(_WORKING % session_id)  # answered: nothing to put back
    if lost and not turn_id:
        client.delete(_RUNNING % session_id)
    else:
        _end(client, session_id, turn_id)
    _next(client, session_id)


def gather(session_id: str, turn_id: Optional[str]) -> List[str]:
    """The texts to answer together with the one the run of *turn_id* was started
    for, oldest first: those already waiting, and those that come while the
    person is still typing.

    They stay on the queue until the person pauses, and are kept with the turn
    before they leave it, so a run that dies or cannot reach Redis loses none:
    the next turn puts back what a dead run had taken.

    Each is checked again, like the one the run was started for: a text whose
    number is off or has changed hands since is dropped.
    """
    client = store._redis()
    if client is None or not turn_id:
        return []
    held = _working(session_id)
    took = held["took"] if held.get("turn") == turn_id else []
    until = time.monotonic() + _LONGEST_WAIT_SECONDS
    waiting, seen = _WAITING % session_id, 0
    # A run whose turn was given away takes nothing: what waits is the next run's.
    while store.recall(_RUNNING % session_id) == turn_id:
        time.sleep(_PAUSE_SECONDS)
        count = client.llen(waiting)
        if count > seen and time.monotonic() < until:
            seen = count
            continue
        came = [raw.decode() if isinstance(raw, bytes) else raw for raw in client.lrange(waiting, 0, -1)]
        took = [raw for raw in took + came if _still_theirs(json.loads(raw))]
        # Kept for longer than the turn: when nobody reports a dead run, its turn just runs out.
        client.set(_WORKING % session_id, json.dumps({"turn": turn_id, "took": took}), ex=2 * _turn_seconds())
        client.ltrim(waiting, len(came), -1)
        return [json.loads(raw)["text"] for raw in took]
    return []


def kept_waiting(session_id: str) -> bool:
    """True once per turn, when a text waits behind a run that is already at work.

    Not while that run still gathers: it answers the text itself.
    """
    client = store._redis()
    if client is None or not client.llen(_WAITING % session_id):
        return False
    turn_id = _working(session_id).get("turn")
    if not turn_id or store.recall(_RUNNING % session_id) != turn_id:
        return False
    return store.claim_once("text-turn:told:%s" % turn_id, _turn_seconds())


def _working(session_id: str) -> Dict[str, Any]:
    return json.loads(store.recall(_WORKING % session_id) or "{}")


def _put_back(client: Any, session_id: str) -> None:
    """Return the texts of a run that died to the front of the queue. One that ended left none."""
    # Not through recall(): it answers "nothing" when Redis fails, and what is kept would be deleted.
    took = json.loads(client.get(_WORKING % session_id) or "{}").get("took")
    if took:
        # Both or neither: put back twice, a text would be answered twice.
        both = client.pipeline(transaction=True)
        both.lpush(_WAITING % session_id, *reversed(took))
        both.delete(_WORKING % session_id)
        both.execute()


def _next(client: Any, session_id: str) -> None:
    """Start the oldest waiting question, unless one is being answered."""
    waiting, running = _WAITING % session_id, _RUNNING % session_id
    while True:
        turn_id = uuid.uuid4().hex
        if not client.set(running, turn_id, nx=True, ex=_turn_seconds()):
            return  # the turn being answered starts the next one when it ends
        try:
            _put_back(client, session_id)
        except Exception:
            _end(client, session_id, turn_id)  # still kept: the next question tries again
            raise
        raw = client.lpop(waiting)
        if raw is None:
            _end(client, session_id, turn_id)
            # One may have arrived while the turn was ours and found it taken.
            if not client.llen(waiting):
                return
            continue
        try:
            question = json.loads(raw)
            started = _run(session_id, turn_id, question)
        except Exception:
            # Not started: it keeps its place, and whoever asked sees the failure.
            client.lpush(waiting, raw)
            _end(client, session_id, turn_id)
            raise
        if started:
            return
        _end(client, session_id, turn_id)  # nobody to answer any more: on to the next one


def _run(session_id: str, turn_id: Optional[str], question: Dict[str, Any]) -> bool:
    """Start the run for one question. False when its asker can no longer be answered."""
    if turn_id and not _still_theirs(question):
        logger.info("[Text] A waiting question was dropped: its number is off or has changed hands")
        return False
    from chat.background.task import run_background_chat

    trigger_metadata = {"source": "text", "phone": question["phone"], "chat_id": question["chat_id"]}
    if turn_id:
        trigger_metadata["turn"] = turn_id
    run_background_chat.delay(
        user_id=question["user_id"],
        session_id=session_id,
        initial_message=question["text"],
        trigger_metadata=trigger_metadata,
        send_notifications=False,
        mode="ask",
    )
    return True


def _still_theirs(question: Dict[str, Any]) -> bool:
    """Whether the number still belongs to the asker and is on: a question that waited may have outlived either."""
    owner = store.find_sender(question["phone"])
    return bool(owner and owner["is_enabled"] and owner["user_id"] == question["user_id"])


def _end(client: Any, session_id: str, turn_id: Optional[str]) -> None:
    """End *turn_id* if it is the one being answered."""
    if not turn_id:
        return
    key = _RUNNING % session_id
    current = client.get(key)
    if isinstance(current, bytes):
        current = current.decode()
    if current == turn_id:
        client.delete(key)


def _turn_seconds() -> int:
    try:
        from chat.background.task import _INVESTIGATION_HARD_TIMEOUT
        return int(_INVESTIGATION_HARD_TIMEOUT) + _GRACE_SECONDS
    except Exception:
        return 3600 + _GRACE_SECONDS
