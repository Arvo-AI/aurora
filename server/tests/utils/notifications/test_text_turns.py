"""One question at a time per text conversation: a text that arrives while one
is being answered waits, starts when that turn ends, and questions keep their
order."""

import pytest

from utils.notifications import text_recipients, text_turns

SESSION = "sess-1"
PHONE = "+14155550001"


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.lists = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    def get(self, key):
        value = self.values.get(key)
        return value.encode() if isinstance(value, str) else value

    def delete(self, key):
        self.values.pop(key, None)

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)

    def lpush(self, key, value):
        self.lists.setdefault(key, []).insert(0, value)

    def lpop(self, key):
        queue = self.lists.get(key) or []
        return queue.pop(0) if queue else None

    def llen(self, key):
        return len(self.lists.get(key) or [])

    def expire(self, key, seconds):
        return True


@pytest.fixture
def turns(monkeypatch):
    """A Redis that remembers, the number confirmed and on for u1, and every started run recorded."""
    state = {"redis": FakeRedis(), "runs": [], "owner": {"user_id": "u1", "is_enabled": True}}

    def start(session_id, turn_id, question):
        if turn_id and not text_turns._still_theirs(question):
            return False
        state["runs"].append({"session": session_id, "turn": turn_id, "text": question["text"]})
        return True

    monkeypatch.setattr(text_recipients, "_redis", lambda: state["redis"])
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone: state["owner"])
    monkeypatch.setattr(text_turns, "_run", start)
    monkeypatch.setattr(text_turns, "_turn_seconds", lambda: 3900)
    state["asked"] = lambda: [run["text"] for run in state["runs"]]
    return state


def _ask(text, session=SESSION):
    text_turns.ask(session, "u1", PHONE, text, "chat-1")


def test_a_question_starts_at_once_when_nothing_is_being_answered(turns):
    _ask("first")
    assert turns["asked"]() == ["first"]
    assert turns["runs"][0]["turn"]


def test_a_second_question_waits_for_the_first_to_end(turns):
    _ask("first")
    _ask("second")
    _ask("third")
    assert turns["asked"]() == ["first"]

    text_turns.done(SESSION, turns["runs"][0]["turn"])
    assert turns["asked"]() == ["first", "second"]
    text_turns.done(SESSION, turns["runs"][1]["turn"])
    assert turns["asked"]() == ["first", "second", "third"]
    text_turns.done(SESSION, turns["runs"][2]["turn"])

    # Nothing is left waiting or running, so the next one starts at once.
    _ask("fourth")
    assert turns["asked"]()[-1] == "fourth"


def test_conversations_do_not_wait_for_each_other(turns):
    _ask("mine")
    _ask("theirs", session="sess-2")
    assert turns["asked"]() == ["mine", "theirs"]


def test_ending_a_turn_twice_starts_one_question(turns):
    _ask("first")
    _ask("second")
    _ask("third")
    first = turns["runs"][0]["turn"]
    text_turns.done(SESSION, first)
    # The end of the task and the sweep for dead workers may both report it.
    text_turns.done(SESSION, first)
    assert turns["asked"]() == ["first", "second"]


def test_a_run_that_was_not_the_turn_ends_nothing(turns):
    _ask("first")
    _ask("second")
    text_turns.done(SESSION, "some-other-turn")
    text_turns.done(SESSION, None)
    assert turns["asked"]() == ["first"]


def test_a_dead_run_that_never_recorded_its_turn_still_hands_it_on(turns):
    _ask("first")
    _ask("second")
    text_turns.done(SESSION, None, lost=True)
    assert turns["asked"]() == ["first", "second"]


def test_a_waiting_question_is_dropped_when_its_number_was_switched_off(turns):
    _ask("first")
    _ask("second")
    _ask("third")
    turns["owner"] = {"user_id": "u1", "is_enabled": False}  # STOP, while the first was answered
    text_turns.done(SESSION, turns["runs"][0]["turn"])
    assert turns["asked"]() == ["first"]
    assert turns["redis"].lists[text_turns._WAITING % SESSION] == []
    assert text_turns._RUNNING % SESSION not in turns["redis"].values

    turns["owner"] = {"user_id": "u2", "is_enabled": True}  # or the number now belongs to someone else
    _ask("fourth")
    assert turns["asked"]() == ["first"]


def test_a_question_that_cannot_be_started_keeps_its_place(turns, monkeypatch):
    _ask("first")
    _ask("second")

    def broken(session_id, turn_id, question):
        raise RuntimeError("no broker")

    monkeypatch.setattr(text_turns, "_run", broken)
    with pytest.raises(RuntimeError):
        text_turns.done(SESSION, turns["runs"][0]["turn"])
    assert turns["redis"].llen(text_turns._WAITING % SESSION) == 1
    assert text_turns._RUNNING % SESSION not in turns["redis"].values


def test_without_redis_the_question_starts_at_once(turns, monkeypatch):
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    _ask("first")
    _ask("second")
    assert turns["asked"]() == ["first", "second"]
    assert [run["turn"] for run in turns["runs"]] == [None, None]
    text_turns.done(SESSION, None)  # nothing to hand on, and nothing breaks


def test_the_run_carries_its_turn(monkeypatch):
    """The real start: the run is told which turn it is, so its end can hand that turn on."""
    import chat.background.task as task

    started = []
    monkeypatch.setattr(task.run_background_chat, "delay", lambda **kwargs: started.append(kwargs))
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone: {"user_id": "u1", "is_enabled": True})
    question = {"user_id": "u1", "phone": PHONE, "text": "why is checkout slow?", "chat_id": "chat-1"}

    assert text_turns._run(SESSION, "turn-7", question) is True
    assert started[0] == {
        "user_id": "u1", "session_id": SESSION, "initial_message": "why is checkout slow?",
        "trigger_metadata": {"source": "text", "phone": PHONE, "chat_id": "chat-1", "turn": "turn-7"},
        "send_notifications": False, "mode": "ask",
    }
    # Without a queue there is no turn to carry, and the run starts as it always did.
    assert text_turns._run(SESSION, None, question) is True
    assert "turn" not in started[1]["trigger_metadata"]
