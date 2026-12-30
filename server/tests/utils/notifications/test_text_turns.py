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

    def lpush(self, key, *values):
        for value in values:
            self.lists.setdefault(key, []).insert(0, value)

    def lpop(self, key):
        queue = self.lists.get(key) or []
        return queue.pop(0) if queue else None

    def lrange(self, key, start, stop):
        assert (start, stop) == (0, -1)
        return [value.encode() for value in self.lists.get(key) or []]

    def ltrim(self, key, start, stop):
        assert stop == -1
        self.lists[key] = (self.lists.get(key) or [])[start:]

    def llen(self, key):
        return len(self.lists.get(key) or [])

    def expire(self, key, seconds):
        return True

    def pipeline(self, transaction):
        assert transaction
        return FakeTransaction(self)


class FakeTransaction:
    """Commands that run together when they are executed."""

    def __init__(self, redis):
        self.redis = redis
        self.commands = []

    def lpush(self, *args):
        self.commands.append((self.redis.lpush, args))

    def delete(self, *args):
        self.commands.append((self.redis.delete, args))

    def execute(self):
        for command, args in self.commands:
            command(*args)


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


# --- one thought in several texts ----------------------------------------------


@pytest.fixture
def pauses(turns, monkeypatch):
    """Time that passes only in gather(); *came* are the texts that arrive during each pause."""
    clock = {"now": 0.0, "came": []}

    def sleep(seconds):
        clock["now"] += seconds
        for text in (clock["came"].pop(0) if clock["came"] else []):
            _ask(text)

    monkeypatch.setattr(text_turns.time, "sleep", sleep)
    monkeypatch.setattr(text_turns.time, "monotonic", lambda: clock["now"])
    return clock


def _turn(turns):
    return turns["runs"][-1]["turn"]


def test_texts_sent_in_a_row_are_answered_together(turns, pauses):
    _ask("is checkout ok")
    pauses["came"] = [["it feels slow"], ["since the deploy"]]
    assert text_turns.gather(SESSION, _turn(turns)) == ["it feels slow", "since the deploy"]
    text_turns.done(SESSION, _turn(turns))
    assert turns["asked"]() == ["is checkout ok"]  # nothing is left to answer on its own


def test_everything_that_waited_for_an_answer_gets_one_answer(turns, pauses):
    _ask("check every service")
    text_turns.gather(SESSION, _turn(turns))
    for text in ("all good?", "continue", "you there"):
        _ask(text)
    text_turns.done(SESSION, _turn(turns))
    assert turns["asked"]() == ["check every service", "all good?"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["continue", "you there"]


def test_someone_who_keeps_typing_does_not_hold_the_answer_back(turns, pauses):
    _ask("first")
    pauses["came"] = [["more"]] * 100
    taken = text_turns.gather(SESSION, _turn(turns))
    assert len(taken) * text_turns._PAUSE_SECONDS == text_turns._LONGEST_WAIT_SECONDS


def test_a_run_delivered_again_still_has_the_texts_it_took(turns, pauses):
    _ask("first")
    _ask("second")
    assert text_turns.gather(SESSION, _turn(turns)) == ["second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["second"]


@pytest.mark.parametrize("recorded", [True, False], ids=["its turn known", "its turn not recorded"])
def test_the_texts_a_dead_run_had_taken_are_answered_by_the_next_one(turns, pauses, recorded):
    for text in ("first", "second", "third"):
        _ask(text)
    dead = _turn(turns)
    assert text_turns.gather(SESSION, dead) == ["second", "third"]
    _ask("fourth")

    text_turns.done(SESSION, dead if recorded else None, lost=True)

    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third", "fourth"]
    assert text_turns.gather(SESSION, dead) == []  # delivered again too late, it takes nothing


@pytest.mark.parametrize("owner", [
    {"user_id": "u1", "is_enabled": False}, {"user_id": "u2", "is_enabled": True}, None,
], ids=["switched off", "someone else's now", "removed"])
def test_a_text_whose_number_is_no_longer_the_askers_is_not_gathered(turns, pauses, owner):
    _ask("first")
    _ask("second")
    turns["owner"] = owner
    assert text_turns.gather(SESSION, _turn(turns)) == []
    turns["owner"] = {"user_id": "u1", "is_enabled": True}
    text_turns.done(SESSION, _turn(turns))
    assert turns["asked"]() == ["first"]  # dropped, not left for the next run


def test_a_dead_run_nobody_reported_leaves_its_texts_to_the_next_question(turns, pauses):
    """Its turn runs out by itself. A second delivery of the task ends before it gathers."""
    for text in ("first", "second", "third"):
        _ask(text)
    text_turns.gather(SESSION, _turn(turns))
    del turns["redis"].values[text_turns._RUNNING % SESSION]

    _ask("fourth")

    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third", "fourth"]


@pytest.mark.parametrize("fails", ["get", "lpush"])
def test_a_redis_that_fails_while_they_are_put_back_leaves_them_for_the_next_question(turns, pauses, monkeypatch, fails):
    for text in ("first", "second", "third"):
        _ask(text)
    text_turns.gather(SESSION, _turn(turns))
    redis = turns["redis"]
    working, failed = getattr(redis, fails), []

    def fails_once(key, *args):
        if key == (text_turns._WORKING if fails == "get" else text_turns._WAITING) % SESSION and not failed:
            failed.append(key)
            raise ConnectionError("redis down")
        return working(key, *args)

    monkeypatch.setattr(redis, fails, fails_once)
    with pytest.raises(ConnectionError):
        text_turns.done(SESSION, None, lost=True)
    assert turns["asked"]() == ["first"]

    _ask("fourth")
    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third", "fourth"]


def test_a_late_run_does_not_answer_texts_that_wait_to_be_put_back(turns, pauses):
    """Its turn ran out, and the texts it took are the next turn's."""
    _ask("first")
    _ask("second")
    late = _turn(turns)
    text_turns.gather(SESSION, late)
    del turns["redis"].values[text_turns._RUNNING % SESSION]

    assert text_turns.gather(SESSION, late) == []

    _ask("third")
    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third"]


def test_texts_that_were_answered_are_not_put_back(turns, pauses):
    """The run ended, and then the sweep reports it lost as well."""
    _ask("first")
    _ask("second")
    turn = _turn(turns)
    text_turns.gather(SESSION, turn)
    text_turns.done(SESSION, turn)
    text_turns.done(SESSION, turn, lost=True)
    text_turns.done(SESSION, None, lost=True)
    assert turns["asked"]() == ["first"]


@pytest.mark.parametrize("fails", ["lrange", "set", "ltrim"])
def test_a_redis_that_fails_while_gathering_loses_no_text(turns, pauses, monkeypatch, fails):
    for text in ("first", "second", "third"):
        _ask(text)
    turn = _turn(turns)

    def down(*args, **kwargs):
        raise ConnectionError("redis down")

    with monkeypatch.context() as broken:
        broken.setattr(turns["redis"], fails, down)
        with pytest.raises(ConnectionError):
            text_turns.gather(SESSION, turn)

    text_turns.done(SESSION, turn)
    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third"]


def test_a_run_whose_turn_is_over_takes_nothing(turns, pauses):
    _ask("first")
    old = _turn(turns)
    text_turns.done(SESSION, old)
    _ask("second")
    _ask("third")
    assert text_turns.gather(SESSION, old) == []
    assert text_turns.gather(SESSION, _turn(turns)) == ["third"]


def test_without_a_turn_there_is_nothing_to_gather(turns, pauses, monkeypatch):
    assert text_turns.gather(SESSION, None) == []
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    assert text_turns.gather(SESSION, "turn-1") == []
    assert text_turns.kept_waiting(SESSION) is False


def test_the_first_text_to_wait_behind_a_working_run_is_told_so_once(turns, pauses):
    _ask("first")
    assert text_turns.kept_waiting(SESSION) is False
    _ask("second, sent in the same breath")
    assert text_turns.kept_waiting(SESSION) is False  # the run answers it itself
    text_turns.gather(SESSION, _turn(turns))

    _ask("third")
    assert text_turns.kept_waiting(SESSION) is True
    _ask("fourth")
    assert text_turns.kept_waiting(SESSION) is False
    text_turns.done(SESSION, _turn(turns))
    text_turns.gather(SESSION, _turn(turns))
    _ask("fifth")
    assert text_turns.kept_waiting(SESSION) is True  # another answer to wait for
