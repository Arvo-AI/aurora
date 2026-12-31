"""One question at a time per conversation, by text or in Slack: a question that
arrives while one is being answered waits, starts when that turn ends, and
questions keep their order."""

import importlib
import json

import pytest

from utils.notifications import text_recipients, text_turns

SESSION = "sess-1"
PHONE = "+14155550001"
_FIND_SENDER = text_recipients.find_sender  # the real one: the fixtures replace it


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.lists = {}
        self.expiries = []
        self.held_for = 0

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

    def ttl(self, key):
        """What is left of a turn's time; *held_for* is how long ago it was taken."""
        return 3900 - self.held_for if key in self.values else -2

    def eval(self, script, keys, key, held, at_most=None):
        """The module's two scripts, which are run against a real Redis before a push."""
        assert keys == 1
        if script is text_turns._END_IF_HELD:
            assert at_most is None
            quiet = True
        else:
            assert script is text_turns._END_IF_QUIET
            quiet = self.ttl(key) <= at_most
        if isinstance(held, bytes):
            held = held.decode()
        if self.values.get(key) == held and quiet:
            self.delete(key)
            return 1
        return 0

    def scan_iter(self, match=None):
        return [key.encode() for key, queue in self.lists.items() if queue and key.startswith(match.rstrip("*"))]

    def expire(self, key, seconds):
        self.expiries.append((key, seconds))
        if key in self.values:
            self.held_for = 0  # a turn's time starts again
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

    def start(session_id, turn_id, question, waited=True):
        if turn_id and not text_turns._still_theirs(question):
            return False
        state["runs"].append({"session": session_id, "turn": turn_id, "text": question["text"]})
        return True

    monkeypatch.setattr(text_recipients, "_redis", lambda: state["redis"])
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone, strict=False: state["owner"])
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


def test_a_turn_is_compared_and_ended_in_one_step():
    """Read first and deleted after, a turn that ran out in between and was taken
    by the next question was ended for it, and two questions ran at once."""
    sent = []

    class OneStep:
        def eval(self, *args):
            sent.append(args)

    text_turns._end(OneStep(), "s1", "t1")
    text_turns._end(OneStep(), "s1", None)

    assert sent == [(text_turns._END_IF_HELD, 1, text_turns._RUNNING % "s1", "t1")]


def test_a_dead_run_does_not_end_the_turn_of_the_question_after_it(turns):
    """Its own end got there first and started the next question: the sweep,
    arriving late with the dead run's turn, must leave that one running alone."""
    _ask("first")
    _ask("second")
    _ask("third")
    first = turns["runs"][0]["turn"]
    text_turns.done(SESSION, first)
    assert turns["asked"]() == ["first", "second"]

    text_turns.done(SESSION, first, lost=True)

    assert turns["asked"]() == ["first", "second"]
    assert text_turns.is_current(SESSION, turns["runs"][1]["turn"])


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

    def broken(session_id, turn_id, question, waited=True):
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
    task = importlib.import_module("chat.background.task")  # the copy a run imports from

    started, reopened = [], []
    monkeypatch.setattr(task.run_background_chat, "delay", lambda **kwargs: started.append(kwargs))
    monkeypatch.setattr(task, "reopen_session", lambda session_id, user_id, meta: reopened.append((session_id, user_id)))
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone, strict=False: {"user_id": "u1", "is_enabled": True})
    question = {"user_id": "u1", "phone": PHONE, "text": "why is checkout slow?", "chat_id": "chat-1"}

    assert text_turns._run(SESSION, "turn-7", question) is True
    # The conversation's last run left it finished: in progress again, a dead worker is noticed.
    assert reopened == [(SESSION, "u1")]
    assert started[0] == {
        "user_id": "u1", "session_id": SESSION, "initial_message": "why is checkout slow?",
        "trigger_metadata": {"source": "text", "phone": PHONE, "chat_id": "chat-1", "turn": "turn-7"},
        "send_notifications": False, "mode": "confirm",
    }
    # Without a queue there is no turn to carry, and the run starts as it always did.
    assert text_turns._run(SESSION, None, question) is True
    assert "turn" not in started[1]["trigger_metadata"]


# --- questions asked in Slack ---------------------------------------------------------

def _slack_run(text):
    return {"user_id": "u1", "session_id": SESSION, "initial_message": text, "incident_id": "inc-1",
            "trigger_metadata": {"source": "slack", "channel": "C1", "thread_ts": "1.1"},
            "provider_preference": None, "send_notifications": False}


@pytest.fixture
def slack_runs(monkeypatch):
    """The real start behind a Redis that remembers: every run that was queued for a worker."""
    task = importlib.import_module("chat.background.task")  # the copy a run imports from

    from routes.slack import slack_events_helpers

    state = {"redis": FakeRedis(), "started": [], "reopened": [], "targets": [], "refused": set()}
    monkeypatch.setattr(slack_events_helpers, "refuse_if_no_longer_allowed",
                        lambda run: run["initial_message"] in state["refused"])
    monkeypatch.setattr(text_recipients, "_redis", lambda: state["redis"])
    monkeypatch.setattr(text_turns, "_turn_seconds", lambda: 3900)
    monkeypatch.setattr(task.run_background_chat, "delay", lambda **kwargs: state["started"].append(kwargs))
    monkeypatch.setattr(task, "reopen_session",
                        lambda session_id, user_id, meta: (state["reopened"].append(session_id),
                                                           state["targets"].append(meta)))
    return state


def test_a_second_slack_question_in_one_chat_waits_for_the_answer_to_the_first(slack_runs):
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    [first] = slack_runs["started"]
    assert first["initial_message"] == "first"
    # The run as Slack asked for it, plus the turn its end hands on.
    turn = first["trigger_metadata"].pop("turn")
    assert first == _slack_run("first")

    text_turns.done(SESSION, turn)
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "second"]
    # Each run reopens the chat as it starts, not when it was asked.
    assert slack_runs["reopened"] == [SESSION, SESSION]


def test_slack_questions_in_different_chats_do_not_wait_for_each_other(slack_runs):
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run("sess-2", dict(_slack_run("other chat"), session_id="sess-2"))
    assert [run["session_id"] for run in slack_runs["started"]] == [SESSION, "sess-2"]


def test_without_redis_a_slack_question_starts_at_once_and_carries_no_turn(slack_runs, monkeypatch):
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "second"]
    assert all("turn" not in run["trigger_metadata"] for run in slack_runs["started"])


def test_a_waiting_text_whose_number_was_turned_off_is_dropped_by_the_real_start(slack_runs, monkeypatch):
    owner = {"user_id": "u1", "is_enabled": True}
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone, strict=False: owner)
    _ask("first")
    _ask("second")
    owner["is_enabled"] = False
    text_turns.done(SESSION, slack_runs["started"][0]["trigger_metadata"]["turn"])
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]

    owner["is_enabled"] = True
    _ask("third")  # the dropped one did not keep the chat's turn
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "third"]


def test_a_slack_question_whose_access_was_turned_off_while_it_waited_does_not_run(slack_runs):
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    text_turns.ask_run(SESSION, _slack_run("third"))
    slack_runs["refused"].add("second")

    text_turns.done(SESSION, slack_runs["started"][0]["trigger_metadata"]["turn"])

    # The refused one is passed over and the chat goes to the next.
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "third"]
    assert slack_runs["reopened"] == [SESSION, SESSION]


def test_a_slack_question_that_starts_as_it_arrives_is_not_checked_a_second_time(slack_runs):
    """It was let in a moment ago, and a new chat it was refused in would be left in progress with no run."""
    slack_runs["refused"].add("first")

    text_turns.ask_run(SESSION, _slack_run("first"))

    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]


def test_a_slack_question_asked_while_another_waits_starts_only_the_one_just_asked_unchecked(slack_runs):
    """The new question frees nothing: when its call finds the turn free, the one
    started is the oldest waiting, and that one sat in the queue. No clock is
    asked how long: the web process and the worker each have their own."""
    waiting = text_turns._WAITING % SESSION
    slack_runs["redis"].rpush(waiting, json.dumps({"run": _slack_run("left waiting"), "id": "older"}))
    slack_runs["refused"].update({"left waiting", "new"})

    text_turns.ask_run(SESSION, _slack_run("new"))

    # The older one is checked and refused; the new one, queued by this call, starts.
    assert [run["initial_message"] for run in slack_runs["started"]] == ["new"]


def test_a_slack_question_queued_without_an_id_is_checked(slack_runs):
    """One queued by the version before this one."""
    slack_runs["refused"].add("old")
    slack_runs["redis"].rpush(text_turns._WAITING % SESSION, json.dumps({"run": _slack_run("old")}))

    text_turns.done(SESSION, None)

    assert slack_runs["started"] == []


def test_questions_still_waiting_are_kept_for_as_long_again_at_each_turn(slack_runs):
    """Four long questions in a row: the last one waited past a limit counted from when it was asked."""
    waiting = text_turns._WAITING % SESSION
    for text in ("first", "second", "third"):
        text_turns.ask_run(SESSION, _slack_run(text))
    asked = len(slack_runs["redis"].expiries)

    text_turns.done(SESSION, slack_runs["started"][0]["trigger_metadata"]["turn"])

    assert slack_runs["redis"].expiries[asked:] == [(waiting, 2 * 3900)]


def test_a_run_is_reopened_with_where_its_own_answer_goes(slack_runs):
    """The sweep answers for a run no worker picked up: with the reply target of
    the question before, it wrote its error over that question's answer."""
    text_turns.ask_run(SESSION, _slack_run("first"))
    [run] = slack_runs["started"]
    assert slack_runs["targets"] == [run["trigger_metadata"]]
    assert slack_runs["targets"][0]["turn"]


def test_a_run_may_start_only_while_its_turn_is_the_one_being_answered(slack_runs):
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    first = slack_runs["started"][0]["trigger_metadata"]["turn"]
    assert text_turns.is_current(SESSION, first) is True

    text_turns.done(SESSION, None, lost=True)  # the sweep took its worker for lost

    second = slack_runs["started"][1]["trigger_metadata"]["turn"]
    assert text_turns.is_current(SESSION, first) is False
    assert text_turns.is_current(SESSION, second) is True
    text_turns.done(SESSION, second)
    assert text_turns.is_current(SESSION, second) is False  # nothing is being answered


class _DownRedis:
    def get(self, key):
        raise ConnectionError("redis down")

    def scan_iter(self, match=None):
        raise ConnectionError("redis down")


@pytest.mark.parametrize("client", [None, _DownRedis()], ids=["no redis", "redis down"])
def test_a_redis_that_cannot_be_asked_stops_no_run_and_lists_no_chat(slack_runs, monkeypatch, client):
    monkeypatch.setattr(text_recipients, "_redis", lambda: client)
    assert text_turns.is_current(SESSION, "any-turn") is True
    assert text_turns.waiting_sessions() == []


def test_a_run_that_is_no_turn_may_always_start(slack_runs):
    assert text_turns.is_current(SESSION, None) is True


def test_only_chats_with_questions_waiting_are_listed(slack_runs):
    text_turns.ask_run(SESSION, _slack_run("first"))               # running, none waiting
    assert text_turns.waiting_sessions() == []
    text_turns.ask_run(SESSION, _slack_run("second"))
    text_turns.ask_run("sess-2", dict(_slack_run("other"), session_id="sess-2"))
    assert text_turns.waiting_sessions() == [SESSION]


def test_a_question_is_put_back_when_redis_fails_as_its_turn_starts(slack_runs):
    redis = slack_runs["redis"]
    for text in ("first", "second", "third"):
        text_turns.ask_run(SESSION, _slack_run(text))
    working, calls = redis.expire, []

    def _fails_once(key, seconds):
        calls.append(key)
        if len(calls) == 1:
            raise ConnectionError("redis down")
        return working(key, seconds)

    redis.expire = _fails_once
    with pytest.raises(ConnectionError):
        text_turns.done(SESSION, slack_runs["started"][0]["trigger_metadata"]["turn"])
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]

    text_turns.done(SESSION, None)  # the next look at the queue finds it where it was
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "second"]


def test_a_reopen_that_fails_leaves_the_question_waiting(slack_runs, monkeypatch):
    task = importlib.import_module("chat.background.task")
    state = {"down": True}

    def _reopen(session_id, user_id, meta):
        if state["down"]:
            raise ConnectionError("db down")

    monkeypatch.setattr(task, "reopen_session", _reopen)
    first = _slack_run("first")
    with pytest.raises(ConnectionError):
        text_turns.ask_run(SESSION, first)
    assert slack_runs["started"] == []  # not started on a chat that is not open for it

    state["down"] = False
    text_turns.restart(SESSION, 300)
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]


@pytest.mark.parametrize("held_for, restarted", [(3000, True), (299, False)], ids=["a dead run's turn", "a turn just taken"])
def test_a_quiet_chat_is_restarted_unless_its_turn_was_taken_since(slack_runs, held_for, restarted):
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    slack_runs["redis"].held_for = held_for

    text_turns.restart(SESSION, 300)

    assert [run["initial_message"] for run in slack_runs["started"]] == (
        ["first", "second"] if restarted else ["first"])


@pytest.mark.parametrize("meanwhile", ["taken", "renewed"])
def test_a_restart_leaves_a_turn_taken_or_renewed_while_it_looked(slack_runs, meanwhile):
    """Between the sweep reading the turn and ending it, the old turn ran out and
    the next question took the chat, or the worker's heartbeat came back: the
    turn is ended only if, in that one step, it is still the same and still quiet."""
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    redis = slack_runs["redis"]
    redis.held_for = 3000
    key = text_turns._RUNNING % SESSION
    held = redis.values[key]
    end_if_quiet = redis.eval

    def changed_first(*args):
        if meanwhile == "taken":
            redis.values[key] = "the-next-questions-turn"
        else:
            text_turns.renew(SESSION, held)
        return end_if_quiet(*args)

    redis.eval = changed_first

    text_turns.restart(SESSION, 300)

    assert redis.values[key] == ("the-next-questions-turn" if meanwhile == "taken" else held)
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]


def test_a_live_question_keeps_its_turn_when_its_chat_reads_as_finished(slack_runs):
    """Someone also asked in the chat on the incident page, which does not queue.
    That run ended and marked the chat finished while the first question was
    still being answered: started then, the second ran beside it."""
    text_turns.ask_run(SESSION, _slack_run("first"))
    text_turns.ask_run(SESSION, _slack_run("second"))
    first = slack_runs["started"][0]["trigger_metadata"]["turn"]
    redis = slack_runs["redis"]
    redis.held_for = 600                      # ten minutes into its answer

    text_turns.renew(SESSION, first)          # its worker's heartbeat
    text_turns.restart(SESSION, 300)

    assert redis.expiries[-1] == (text_turns._RUNNING % SESSION, text_turns._turn_seconds())
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first"]

    redis.held_for = 600                      # the worker died: no beat for ten minutes
    text_turns.restart(SESSION, 300)
    assert [run["initial_message"] for run in slack_runs["started"]] == ["first", "second"]


@pytest.mark.parametrize("turn", ["some-earlier-turn", None])
def test_only_the_run_whose_turn_it_is_renews_it(slack_runs, turn):
    text_turns.ask_run(SESSION, _slack_run("first"))
    redis = slack_runs["redis"]
    redis.held_for = 600
    before = list(redis.expiries)

    text_turns.renew(SESSION, turn)

    assert redis.expiries == before
    assert redis.held_for == 600


def test_renewing_needs_redis(slack_runs, monkeypatch):
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    text_turns.renew(SESSION, "t1")  # nothing to renew, nothing raised


def test_restarting_needs_redis(slack_runs, monkeypatch):
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    text_turns.restart(SESSION, 300)
    assert slack_runs["started"] == []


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


def test_a_database_that_fails_while_a_number_is_checked_loses_no_text(turns, pauses, monkeypatch):
    """The lookup answers "nobody" to everyone else, which here would drop what they texted."""
    for text in ("first", "second", "third"):
        _ask(text)

    def down():
        raise ConnectionError("database down")

    with monkeypatch.context() as broken:
        broken.setattr(text_recipients, "find_sender", _FIND_SENDER)
        broken.setattr(text_recipients.db_pool, "get_admin_connection", down)
        assert text_recipients.find_sender(PHONE) is None
        with pytest.raises(ConnectionError):  # while the run of the first gathers
            text_turns.gather(SESSION, _turn(turns))
        with pytest.raises(ConnectionError):  # and when it ends, and the second would start
            text_turns.done(SESSION, _turn(turns))
    assert turns["asked"]() == ["first"]

    text_turns.restart(SESSION, 0)  # the sweep for chats with questions waiting
    assert turns["asked"]() == ["first", "second"]
    assert text_turns.gather(SESSION, _turn(turns)) == ["third"]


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


def test_a_run_that_dies_after_its_answer_has_nothing_answered_again(turns):
    _ask("first")
    turn = turns["runs"][0]["turn"]
    _ask("second")
    assert text_turns.gather(SESSION, turn) == ["second"]
    text_turns.answered(SESSION, turn)
    text_turns.done(SESSION, turn, lost=True)
    assert [run["text"] for run in turns["runs"]] == ["first"]


def test_a_run_that_ended_without_an_answer_does_not_count_as_answered(turns):
    """The sweep still has to tell them: the run may have failed to say so itself."""
    _ask("first")
    text_turns.done(SESSION, turns["runs"][0]["turn"])
    assert text_turns.is_answered(turns["runs"][0]["turn"]) is False
