"""One question at a time per conversation: texts, and questions asked in Slack.

Texts from one person share a conversation for a while, and so do the messages
of a Slack thread, or an owner's questions about an incident. A run loads the
conversation when it starts and saves all of it when it ends, so two runs at
once each save a conversation without the other's question, and the second
never sees the first one's answer. In Slack the answer sent is the newest one
saved, so both questions would get the same one. Questions therefore wait their
turn: one that arrives while another is being answered is queued, and starts
when that run has saved its turn and sent its answer.

People text one thought in several messages. A run therefore answers every text
that waits when it starts, together (``gather``), and not one text per run.

A turn ends through ``done``: at the end of the task, and from the sweep for
dead workers when the task never got there. If neither happens the turn ends by
itself after the longest a run may take, counted from its worker's last
heartbeat, and the next question starts the queue again.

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
_ANSWERED = "text-turn:answered:%s"  # a turn whose answer went out
# Longer than any run, so a turn never ends under a run that is still going.
_GRACE_SECONDS = 300
# A run starts when nothing new has come for this long, and waits no longer than
# this in all for someone who keeps typing.
_PAUSE_SECONDS = 4
_LONGEST_WAIT_SECONDS = 20


def ask(session_id: str, user_id: str, phone: str, text: str, chat_id: str) -> None:
    """Queue a text on its conversation, and start it when nothing else is being answered there."""
    _queue(session_id, {"user_id": user_id, "phone": phone, "text": text, "chat_id": chat_id})


def ask_run(session_id: str, run: Dict[str, Any]) -> None:
    """The same for a question from elsewhere: *run* is the keyword arguments of its
    ``run_background_chat``."""
    _queue(session_id, {"run": run, "id": uuid.uuid4().hex})


def _queue(session_id: str, question: Dict[str, Any]) -> None:
    client = store._redis()
    if client is None:
        _run(session_id, None, question)
        return
    key = _WAITING % session_id
    client.rpush(key, json.dumps(question))
    client.expire(key, 2 * _turn_seconds())
    # Started by this very call, it was let in a moment ago by the caller.
    _next(client, session_id, just_asked=question.get("id"))


def done(session_id: str, turn_id: Optional[str], lost: bool = False) -> None:
    """The turn *turn_id* is over: the next question of the conversation may start.

    Safe to call twice for one turn, and for a run that was not a turn: only
    the turn being answered is ended, and the queue is looked at either way.

    *lost*: the conversation's run is known to be dead (its worker was killed)
    and may not have recorded which turn it was. Whatever turn is being
    answered is then that run's, and it is ended. A run records its turn when
    it is started (reopen_session), before any worker has it, so a turn it did
    record is the only one ended for it: the one being answered may by then be
    the next question's.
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


def answered(session_id: str, turn_id: Optional[str]) -> None:
    """The answer is out, though its run may still tidy up: nothing to put back
    if that run dies, and a text that comes now is not told to wait."""
    client = store._redis()
    if client is None or not turn_id:
        return
    store.remember(_ANSWERED % turn_id, "1", _turn_seconds())
    if _working(session_id).get("turn") == turn_id:
        client.delete(_WORKING % session_id)


def is_answered(turn_id: Optional[str]) -> bool:
    """Whether this turn's answer went out: no error text may follow it."""
    return bool(turn_id and store.recall(_ANSWERED % turn_id))


def renew(session_id: str, turn_id: Optional[str]) -> None:
    """The run of *turn_id* is alive: its turn counts as just taken.

    Called with the worker's heartbeat. It is what tells ``restart`` a live
    run's turn from a dead one's when the conversation itself reads as finished
    (another run in it, one that does not queue, ended meanwhile).
    """
    if not turn_id or not session_id:
        return
    client = store._redis()
    if client is None:
        return
    key = _RUNNING % session_id
    current = client.get(key)
    if isinstance(current, bytes):
        current = current.decode()
    if current == turn_id:
        client.expire(key, _turn_seconds())


# Ends the turn KEYS[1] if it is still ARGV[1] and has at most ARGV[2] seconds
# left. In one step: a heartbeat that renews it in between keeps it.
_END_IF_QUIET = """
if redis.call('get', KEYS[1]) == ARGV[1] and redis.call('ttl', KEYS[1]) <= tonumber(ARGV[2]) then
    return redis.call('del', KEYS[1])
end
return 0
"""


def restart(session_id: str, quiet_seconds: int) -> None:
    """Start the next question of a conversation that has had no run for
    *quiet_seconds*: a turn still held there is a dead run's.

    A turn taken or renewed more recently than that is left alone. It is held
    by a question that is about to run, or by one whose worker still beats.
    """
    client = store._redis()
    if client is None or not session_id:
        return
    running = _RUNNING % session_id
    held = client.get(running)
    if held is not None and not client.eval(_END_IF_QUIET, 1, running, held, _turn_seconds() - quiet_seconds):
        return  # renewed or taken since: whoever holds it starts the next one
    _next(client, session_id)


def is_current(session_id: str, turn_id: Optional[str]) -> bool:
    """Whether the run of *turn_id* may still start: False once its turn was ended
    for it (its worker was taken for lost) or has run out. A run that is not a
    turn, or a Redis that cannot be asked, does not stop a run."""
    if not turn_id:
        return True
    try:
        client = store._redis()
        if client is None:
            return True
        current = client.get(_RUNNING % session_id)
    except Exception:
        logger.warning("[Text] Could not check the turn of session %s", session_id, exc_info=True)
        return True
    if isinstance(current, bytes):
        current = current.decode()
    return current == turn_id


def waiting_sessions() -> list:
    """The conversations that have questions waiting."""
    try:
        client = store._redis()
        if client is None:
            return []
        prefix = _WAITING % ""
        keys = [k.decode() if isinstance(k, bytes) else k for k in client.scan_iter(match=prefix + "*")]
        return [key[len(prefix):] for key in keys]
    except Exception:
        logger.warning("[Text] Could not list the conversations with questions waiting", exc_info=True)
        return []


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


def _next(client: Any, session_id: str, just_asked: Optional[str] = None) -> None:
    """Start the oldest waiting question, unless one is being answered.

    *just_asked*: the id of the question the caller has queued this moment.
    """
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
            # Those still waiting are kept for as long again: each turn before them
            # may take its full time.
            client.expire(waiting, 2 * _turn_seconds())
            question = json.loads(raw)
            started = _run(session_id, turn_id, question, waited=not just_asked or question.get("id") != just_asked)
        except Exception:
            # Not started: it keeps its place, and whoever asked sees the failure.
            client.lpush(waiting, raw)
            _end(client, session_id, turn_id)
            raise
        if started:
            return
        _end(client, session_id, turn_id)  # nobody to answer any more: on to the next one


def _run(session_id: str, turn_id: Optional[str], question: Dict[str, Any], waited: bool = True) -> bool:
    """Start the run for one question. False when its asker can no longer be answered.

    *waited*: False only for the question the caller queued and starts in one
    call, which was let in a moment ago. Any other sat in the queue.
    """
    from chat.background.task import reopen_session, run_background_chat

    run = question.get("run")
    if run is not None and turn_id and run["trigger_metadata"].get("source") == "slack" and waited:
        from routes.slack.slack_events_helpers import refuse_if_no_longer_allowed
        if refuse_if_no_longer_allowed(run):
            return False
    if run is None:
        if turn_id and not _still_theirs(question):
            logger.info("[Text] A waiting question was dropped: its number is off or has changed hands")
            return False
        run = {
            "user_id": question["user_id"],
            "session_id": session_id,
            "initial_message": question["text"],
            "trigger_metadata": {"source": "text", "phone": question["phone"], "chat_id": question["chat_id"]},
            "send_notifications": False,
            "mode": "confirm",  # reads; a change waits for a YES (utils.auth.waiting_yes)
        }
    if turn_id:
        run["trigger_metadata"] = dict(run["trigger_metadata"], turn=turn_id)
    reopen_session(session_id, run["user_id"], run["trigger_metadata"])
    run_background_chat.delay(**run)
    return True


def _still_theirs(question: Dict[str, Any]) -> bool:
    """Whether the number still belongs to the asker and is on: a question that waited may have outlived either.

    Raises when that cannot be looked up: the question then stays on the queue, and is not dropped.
    """
    owner = store.find_sender(question["phone"], strict=True)
    return bool(owner and owner["is_enabled"] and owner["user_id"] == question["user_id"])


# Ends the turn KEYS[1] if it is still ARGV[1]. In one step: a turn that ran out
# and was taken by the next question in between is not ended for it.
_END_IF_HELD = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def _end(client: Any, session_id: str, turn_id: Optional[str]) -> None:
    """End *turn_id* if it is the one being answered."""
    if turn_id:
        client.eval(_END_IF_HELD, 1, _RUNNING % session_id, turn_id)


def _turn_seconds() -> int:
    try:
        from chat.background.task import _INVESTIGATION_HARD_TIMEOUT
        return int(_INVESTIGATION_HARD_TIMEOUT) + _GRACE_SECONDS
    except Exception:
        return 3600 + _GRACE_SECONDS
