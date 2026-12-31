"""A correlated alert queued for a run that makes no further model call is
saved to the chat when the run ends, however it ends."""

from __future__ import annotations

import importlib
import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

import utils.cache.redis_client as redis_client

# task.py refuses to import without Redis. Leave a live client alone.
if redis_client.get_redis_client() is None:
    redis_client.get_redis_client = lambda: MagicMock(name="redis")

from chat.background import context_updates

USER = "u1"
SESSION = "11111111-1111-1111-1111-111111111111"
KEY = f"rca_context_updates:{USER}:{SESSION}"
READ = KEY + ":read"


class FakeRedis:
    def __init__(self):
        self.lists = {}
        self.values = {}
        self.expiries = {}
        self.fail = set()   # commands that raise

    def _may_fail(self, command):
        if command in self.fail:
            raise ConnectionError("redis down")

    def rpush(self, key, value):
        self._may_fail("rpush")
        self.lists.setdefault(key, []).append(value)

    def expire(self, key, seconds):
        self.expiries[key] = seconds

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def lindex(self, key, index):
        queue = self.lists.get(key) or []
        return queue[index] if index < len(queue) else None

    def lrem(self, key, count, value):
        self._may_fail("lrem")
        assert count == 1
        queue = self.lists.get(key) or []
        if value in queue:
            queue.remove(value)
        if not queue:
            self.lists.pop(key, None)

    def scan_iter(self, match=None):
        prefix = match.rstrip("*")
        return [key.encode() for key in list(self.lists) + list(self.values) if key.startswith(prefix)]

    def eval(self, script, numkeys, source, target, limit, ttl):
        """What _SET_ASIDE does in one step: the first *limit* of *source* go to the end of *target*."""
        self._may_fail("eval")
        assert script is context_updates._SET_ASIDE
        assert numkeys == 2
        queue = self.lists.get(source) or []
        items, rest = queue[:limit], queue[limit:]
        if items:
            self.lists.setdefault(target, []).extend(items)
            self.expiries[target] = ttl
            if rest:
                self.lists[source] = rest
            else:
                self.lists.pop(source, None)
        return items


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(context_updates, "get_redis_client", lambda: fake)
    return fake


@pytest.fixture
def chat(monkeypatch):
    """The chat's status as each read finds it, and what was appended to it."""
    state = {"statuses": ["in_progress"], "appended": [], "append_ok": True, "by_session": {}}

    def status(user_id, session_id):
        if session_id in state["by_session"]:
            return state["by_session"][session_id]
        return state["statuses"].pop(0) if len(state["statuses"]) > 1 else state["statuses"][0]

    def append(user_id, session_id, update):
        ok = state["append_ok"] and update["payload"]["title"] not in state.get("unsavable", ())
        if ok:
            state["appended"].append(update["payload"]["title"])
        return ok

    monkeypatch.setattr(context_updates, "_get_session_status", status)
    monkeypatch.setattr(context_updates, "_append_context_update_to_completed_session", append)
    return state


def _alert(title):
    return context_updates.enqueue_rca_context_update(USER, SESSION, "datadog", {"title": title})


def test_an_alert_for_a_running_chat_waits_and_is_saved_when_the_run_ends(redis, chat):
    assert _alert("db-2 lag") is True
    assert _alert("api 5xx") is True
    assert chat["appended"] == []
    assert len(redis.lists[KEY]) == 2
    assert redis.expiries[KEY] == context_updates._RCA_UPDATE_TTL_SECONDS

    assert context_updates.save_queued_updates(USER, SESSION) == 2

    assert chat["appended"] == ["db-2 lag", "api 5xx"]
    assert KEY not in redis.lists
    assert context_updates.save_queued_updates(USER, SESSION) == 0    # a second end saves nothing twice
    assert chat["appended"] == ["db-2 lag", "api 5xx"]


def _queued_titles(redis, key=KEY):
    return [json.loads(raw)["payload"]["title"] for raw in redis.lists.get(key, [])]


def test_an_alert_that_cannot_be_saved_stays_queued_and_keeps_its_place(redis, chat):
    _alert("db-2 lag")
    _alert("api 5xx")
    chat["unsavable"] = {"api 5xx"}

    assert context_updates.save_queued_updates(USER, SESSION) == 1

    assert chat["appended"] == ["db-2 lag"]
    assert _queued_titles(redis) == ["api 5xx"]     # never taken off the queue, so nothing to put back
    chat["unsavable"] = set()
    assert context_updates.save_queued_updates(USER, SESSION) == 1
    assert chat["appended"] == ["db-2 lag", "api 5xx"]
    assert KEY not in redis.lists


def test_an_alert_that_can_never_be_saved_does_not_hold_back_the_ones_behind_it(redis, chat):
    _alert("bad one")
    _alert("db-2 lag")
    _alert("api 5xx")
    chat["unsavable"] = {"bad one"}

    assert context_updates.save_queued_updates(USER, SESSION) == 2
    assert context_updates.save_queued_updates(USER, SESSION) == 0

    assert chat["appended"] == ["db-2 lag", "api 5xx"]
    assert _queued_titles(redis) == ["bad one"]


def test_a_pass_ends_when_nothing_in_the_queue_can_be_saved(redis, chat):
    for n in range(3):
        _alert(f"alert {n}")
    chat["append_ok"] = False

    assert context_updates.save_queued_updates(USER, SESSION) == 0
    assert len(redis.lists[KEY]) == 3


@pytest.mark.parametrize("payload, shown", [
    ({"event": "inserted", "title": "INC0012 disk full"}, "**Alert:** INC0012 disk full"),      # ServiceNow
    ({"event": {"data": "x"}, "title": "t1"}, "**Alert:** t1"),
    ({"event": {"data": {"title": "pd", "body": "text", "service": "api"}}}, "**Alert:** pd"),
    ({"title": "t2", "tags": "service:api", "scope": 7}, "**Alert:** t2"),
    ({"title": "t3", "body": 404}, "**Details:** 404"),
    ("not a mapping", "**Alert:** Correlated incident"),
])
def test_an_alert_of_any_shape_is_written_out(payload, shown):
    text = context_updates._format_updates_for_prompt([{"source": "servicenow", "payload": payload}])

    assert shown in text
    assert text.startswith("**New Correlated Alert from Servicenow**")


@pytest.mark.parametrize("raw", ["[1, 2]", "7", "not json"])
def test_a_queue_entry_that_is_not_an_alert_is_still_one_update(raw):
    update = context_updates._decode_update(raw)

    assert update["id"]
    assert {key: value for key, value in update.items() if key != "id"} == {"payload": raw}


def test_an_alert_is_kept_when_redis_fails_after_it_was_saved(redis, chat):
    """Saved twice is the price: taken off first, a failed save lost it."""
    _alert("db-2 lag")
    redis.fail = {"lrem"}

    assert context_updates.save_queued_updates(USER, SESSION) == 0

    assert chat["appended"] == ["db-2 lag"]
    assert _queued_titles(redis) == ["db-2 lag"]
    assert redis.values == {}                        # the next attempt is not locked out
    redis.fail = set()
    assert context_updates.save_queued_updates(USER, SESSION) == 1
    assert KEY not in redis.lists


def test_two_savers_do_not_save_the_same_alert(redis, chat):
    _alert("db-2 lag")
    redis.values[f"{KEY}:saving"] = "1"              # another worker is saving this chat's alerts

    assert context_updates.save_queued_updates(USER, SESSION) == 0

    assert chat["appended"] == []
    assert _queued_titles(redis) == ["db-2 lag"]
    assert redis.values == {f"{KEY}:saving": "1"}    # the other saver's hold is not let go


def test_an_alert_a_run_read_meanwhile_is_not_taken_from_the_ones_after_it(redis, chat, monkeypatch):
    """A run drained the queue for its model while the first alert was being
    saved, and a new alert arrived: that new one is still unsaved."""
    _alert("db-2 lag")
    save = context_updates._append_context_update_to_completed_session

    def save_while_the_queue_changes(user_id, session_id, update):
        if update["payload"]["title"] == "db-2 lag":
            context_updates.drain_rca_context_updates(USER, SESSION)
            _alert("api 5xx")
        return save(user_id, session_id, update)

    monkeypatch.setattr(context_updates, "_append_context_update_to_completed_session", save_while_the_queue_changes)

    assert context_updates.save_queued_updates(USER, SESSION) == 2
    assert chat["appended"] == ["db-2 lag", "api 5xx"]


def test_an_alert_for_a_finished_chat_that_cannot_be_saved_is_queued_for_the_sweep(redis, chat):
    chat["statuses"] = ["completed"]
    chat["append_ok"] = False

    assert _alert("db-2 lag") is True
    assert _queued_titles(redis) == ["db-2 lag"]

    redis.fail = {"rpush"}
    assert _alert("api 5xx") is False                # neither saved nor queued: the caller is told


def test_the_sweep_saves_what_was_left_queued_for_chats_with_no_run(redis, chat):
    running, finished = "22222222-2222-2222-2222-222222222222", "33333333-3333-3333-3333-333333333333"
    chat["by_session"] = {running: "in_progress", finished: "failed"}
    for session, title in ((running, "for the running one"), (finished, "left behind")):
        redis.rpush(f"rca_context_updates:{USER}:{session}", json.dumps({"payload": {"title": title}}))
    redis.values[f"rca_context_updates:{USER}:{running}:saving"] = "1"   # not a queue
    redis.rpush("rca_context_updates:odd-key", "x")                      # nobody's: skipped, not a crash

    assert context_updates.save_updates_left_queued() == 1

    assert chat["appended"] == ["left behind"]
    assert _queued_titles(redis, f"rca_context_updates:{USER}:{running}") == ["for the running one"]


def test_one_pass_saves_a_bounded_number_and_leaves_the_rest_for_the_next(redis, chat):
    for n in range(context_updates._SAVED_AT_ONCE + 1):
        _alert(f"alert {n}")

    assert context_updates.save_queued_updates(USER, SESSION) == context_updates._SAVED_AT_ONCE
    assert _queued_titles(redis) == [f"alert {context_updates._SAVED_AT_ONCE}"]
    assert context_updates.save_queued_updates(USER, SESSION) == 1


@pytest.mark.parametrize("user, session", [("", SESSION), (USER, "")])
def test_nothing_is_saved_for_nobody(redis, chat, user, session):
    assert context_updates.save_queued_updates(user, session) == 0
    assert redis.values == {}


def test_the_sweep_has_nothing_to_save_without_redis(monkeypatch, chat):
    monkeypatch.setattr(context_updates, "get_redis_client", lambda: None)
    assert context_updates.save_updates_left_queued() == 0


def test_an_alert_pushed_just_after_the_run_ended_is_saved_at_once(redis, chat):
    # Running when the alert looked, finished by the time it was on the queue.
    chat["statuses"] = ["in_progress", "completed"]

    assert _alert("db-2 lag") is True

    assert chat["appended"] == ["db-2 lag"]
    assert KEY not in redis.lists


def test_an_alert_for_a_finished_chat_never_touches_the_queue(redis, chat):
    chat["statuses"] = ["completed"]

    assert _alert("db-2 lag") is True

    assert chat["appended"] == ["db-2 lag"]
    assert redis.lists == {}


def test_without_redis_the_alert_is_reported_as_not_queued(monkeypatch, chat):
    monkeypatch.setattr(context_updates, "get_redis_client", lambda: None)

    assert _alert("db-2 lag") is False
    assert context_updates.save_queued_updates(USER, SESSION) == 0
    assert chat["appended"] == []


def _id_of(raw):
    return context_updates._decode_update(raw)["id"]


def test_an_alert_a_run_reads_is_set_aside_not_deleted(redis):
    """The run has it in memory only: deleted here, a run that then fails takes it along."""
    first, second = json.dumps({"payload": {"title": "a"}}), "not json"
    redis.rpush(KEY, first)
    redis.rpush(KEY, second)

    assert context_updates.drain_rca_context_updates(USER, SESSION) == [
        {"payload": {"title": "a"}, "id": _id_of(first)}, {"payload": "not json", "id": _id_of(second)},
    ]
    assert KEY not in redis.lists
    assert redis.lists[READ] == [first, second]
    assert redis.expiries[READ] == context_updates._RCA_UPDATE_TTL_SECONDS
    assert context_updates.drain_rca_context_updates(USER, SESSION) == []     # read once


def test_nothing_read_sets_nothing_aside(redis):
    assert context_updates.drain_rca_context_updates(USER, SESSION) == []
    assert (redis.lists, redis.expiries) == ({}, {})


def test_a_read_that_fails_leaves_the_alerts_queued(redis, chat):
    _alert("db-2 lag")
    redis.fail.add("eval")

    assert context_updates.drain_rca_context_updates(USER, SESSION) == []
    assert _queued_titles(redis) == ["db-2 lag"]
    assert READ not in redis.lists


def test_an_alert_queued_before_alerts_had_ids_is_known_by_the_same_id_each_time():
    """The run that reads it and the save at its end must agree on which alert it is."""
    raw = json.dumps({"source": "datadog", "payload": {"title": "queued by the version before"}})

    first, again = context_updates._decode_update(raw), context_updates._decode_update(raw)

    assert first["id"] == again["id"]
    assert len(first["id"]) == 32
    assert context_updates._decode_update(raw.replace("before", "after"))["id"] != first["id"]
    assert context_updates._decode_update(json.dumps({"id": "its-own", "payload": {}}))["id"] == "its-own"
    assert context_updates._decode_update(raw.encode())["id"] == first["id"]


def test_one_model_call_is_handed_a_bounded_number(redis, chat):
    for n in range(context_updates._READ_AT_ONCE + 2):
        _alert(f"alert {n}")

    assert len(context_updates.drain_rca_context_updates(USER, SESSION)) == context_updates._READ_AT_ONCE
    assert len(context_updates.drain_rca_context_updates(USER, SESSION)) == 2


def test_alerts_a_run_read_and_never_saved_are_saved_when_it_ends_before_the_unread_ones(redis, chat):
    _alert("read by the run")
    context_updates.drain_rca_context_updates(USER, SESSION)
    _alert("arrived after its last call")

    assert context_updates.save_queued_updates(USER, SESSION) == 2

    assert chat["appended"] == ["read by the run", "arrived after its last call"]
    assert redis.lists == {}


def test_the_sweep_saves_what_a_dead_run_had_read(redis, chat):
    _alert("read, then the worker died")
    context_updates.drain_rca_context_updates(USER, SESSION)
    chat["statuses"] = ["failed"]

    assert context_updates.save_updates_left_queued() == 1

    assert chat["appended"] == ["read, then the worker died"]
    assert redis.lists == {}


def test_the_sweep_looks_at_a_chat_once_whatever_lists_it_has(redis, chat, monkeypatch):
    _alert("read")
    context_updates.drain_rca_context_updates(USER, SESSION)
    _alert("not read")
    chat["statuses"] = ["completed"]
    looked = []
    save = context_updates.save_queued_updates
    monkeypatch.setattr(context_updates, "save_queued_updates", lambda u, s: looked.append((u, s)) or save(u, s))

    assert context_updates.save_updates_left_queued() == 2
    assert looked == [(USER, SESSION)]


def test_every_alert_carries_an_id_of_its_own(redis, chat):
    _alert("a")
    _alert("b")

    first, second = (json.loads(raw)["id"] for raw in redis.lists[KEY])
    assert all((first, second))
    assert first != second


def test_a_finished_run_that_finds_the_chat_closed_saves_what_it_just_read(redis, chat):
    """Its status is read after the queue: the chat was cancelled in between."""
    _alert("db-2 lag")
    chat["statuses"] = ["cancelled"]
    state = MagicMock(is_background=True, rca_context={"x": 1}, user_id=USER, session_id=SESSION, messages=[])

    assert context_updates.apply_rca_context_updates(state) is None

    assert chat["appended"] == ["db-2 lag"]
    assert (redis.lists, state.messages) == ({}, [])


# --- the places a run ends ---

@pytest.fixture
def task():
    return importlib.import_module("chat.background.task")


@pytest.fixture
def saved(monkeypatch):
    calls = []
    monkeypatch.setattr(context_updates, "save_queued_updates", lambda user, session: calls.append((user, session)))
    return calls


def _pool(rowcount):
    cursor = MagicMock()
    cursor.rowcount = rowcount
    cursor.fetchone.return_value = ("completed",)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    return pool


@pytest.mark.parametrize("status, rowcount, saves", [
    ("completed", 1, True),
    ("failed", 1, True),
    ("cancelled", 1, True),
    ("in_progress", 1, False),     # a run starting reads the queue itself
    ("completed", 0, False),       # already ended: that end saved them
])
def test_ending_a_run_saves_its_queued_alerts(monkeypatch, task, saved, status, rowcount, saves):
    monkeypatch.setattr(task, "db_pool", _pool(rowcount))
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(task, "_propagate_suggestion_status", lambda *a: None)

    task._update_session_status(SESSION, status, user_id=USER)

    assert saved == ([(USER, SESSION)] if saves else [])


def test_a_failure_to_save_alerts_does_not_fail_the_status_change(monkeypatch, task):
    monkeypatch.setattr(task, "db_pool", _pool(1))
    monkeypatch.setattr(task, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(task, "_propagate_suggestion_status", lambda *a: None)

    def boom(user, session):
        raise RuntimeError("redis down")

    monkeypatch.setattr(context_updates, "save_queued_updates", boom)

    task._update_session_status(SESSION, "completed", user_id=USER)   # does not raise


@pytest.mark.parametrize("source", ["slack", "text", "datadog", None])
def test_the_sweep_saves_the_alerts_of_a_run_whose_worker_died(monkeypatch, task, saved, source):
    for name in ("_send_response_to_slack", "_send_response_to_text"):
        monkeypatch.setattr(task, name, lambda *a, **k: True)
    from utils.notifications import text_turns
    monkeypatch.setattr(text_turns, "done", lambda *a, **k: None)
    ui_state = {"triggerMetadata": {"source": source}} if source else None

    task._notify_orphaned_chat_reply(USER, SESSION, ui_state)

    assert saved == [(USER, SESSION)]


# --- against a real Postgres (skipped where there is none) ---

@pytest.fixture
def chats(db_session, monkeypatch, task):
    """A temporary chat_sessions table both modules write to through the test's connection."""
    with db_session.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE chat_sessions (id varchar(50), user_id text, status text, "
                       "messages jsonb, updated_at timestamp)")

    @contextmanager
    def connection():
        yield db_session

    pool = MagicMock()
    pool.get_admin_connection = connection
    pool.get_user_connection = connection
    for module in (task, context_updates):
        monkeypatch.setattr(module, "db_pool", pool)
        monkeypatch.setattr(module, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(task, "_propagate_suggestion_status", lambda *a: None)
    return db_session


def _messages(conn, session):
    with conn.cursor() as cursor:
        cursor.execute("SELECT messages FROM chat_sessions WHERE id = %s", (session,))
        return cursor.fetchone()[0]


def test_an_alert_that_arrives_during_a_follow_up_is_in_the_chat_when_it_ends(chats, redis, task):
    session = str(uuid.uuid4())
    answered = [{"sender": "user", "text": "why?", "message_number": 1},
                {"sender": "bot", "text": "because", "message_number": 2,
                 "toolCalls": [{"id": "t1", "tool_name": "cloud_exec"}]}]
    with chats.cursor() as cursor:
        cursor.execute("INSERT INTO chat_sessions VALUES (%s, %s, 'in_progress', %s::jsonb, NOW())",
                       (session, USER, json.dumps(answered)))

    assert context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": "db-2 lag"}) is True
    assert len(_messages(chats, session)) == 2          # the run may still save over the chat

    task._update_session_status(session, "completed", user_id=USER)

    messages = _messages(chats, session)
    assert [m["message_number"] for m in messages] == [1, 2, 3]
    card = messages[2]["toolCalls"][0]
    assert card["tool_name"] == "rca_context_update"
    assert "db-2 lag" in card["output"]
    assert redis.lists == {}

    # A second alert finds the chat finished and goes straight in.
    assert context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": "api 5xx"}) is True
    assert "api 5xx" in _messages(chats, session)[3]["toolCalls"][0]["output"]


def _chat_in_progress(chats, messages):
    session = str(uuid.uuid4())
    with chats.cursor() as cursor:
        cursor.execute("INSERT INTO chat_sessions VALUES (%s, %s, 'in_progress', %s::jsonb, NOW())",
                       (session, USER, json.dumps(messages)))
    return session


def _cards(chats, session):
    return [call for m in _messages(chats, session) for call in m.get("toolCalls") or []
            if call["tool_name"] == "rca_context_update"]


@pytest.mark.parametrize("status", ["failed", "cancelled", "completed"])
def test_an_alert_a_run_read_before_it_failed_is_in_the_chat(chats, redis, task, status):
    """The run showed it to the model and then raised: its messages, the alert's card among them, were never saved."""
    session = _chat_in_progress(chats, [{"sender": "user", "text": "why?", "message_number": 1}])
    context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": "db-2 lag"})
    [read] = context_updates.drain_rca_context_updates(USER, session)
    assert read["payload"] == {"title": "db-2 lag"}
    assert _cards(chats, session) == []

    task._update_session_status(session, status, user_id=USER)

    [card] = _cards(chats, session)
    assert "db-2 lag" in card["output"]
    assert card["id"] == f"rca_context_update_{read['id']}"
    assert json.loads(card["input"])["update_ids"] == [read["id"]]
    assert redis.lists == {}


def test_an_alert_whose_card_the_run_saved_is_not_saved_a_second_time(chats, redis, task):
    session = _chat_in_progress(chats, [{"sender": "user", "text": "why?", "message_number": 1}])
    for title in ("db-2 lag", "api 5xx"):
        context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": title})
    read = context_updates.drain_rca_context_updates(USER, session)
    # What the run saves: one card for all it was handed in that model call.
    run_card = {"id": "c1", "tool_name": "rca_context_update", "output": "both",
                "input": json.dumps({"update_count": 2, "update_ids": [u["id"] for u in read]})}
    with chats.cursor() as cursor:
        cursor.execute("UPDATE chat_sessions SET messages = %s::jsonb WHERE id = %s",
                       (json.dumps([{"sender": "bot", "text": "", "toolCalls": [run_card]}]), session))

    task._update_session_status(session, "completed", user_id=USER)

    assert _cards(chats, session) == [run_card]
    assert redis.lists == {}


def test_an_alert_the_run_showed_no_card_for_is_saved_beside_the_one_it_did(chats, redis, task):
    session = _chat_in_progress(chats, [])
    for title in ("db-2 lag", "api 5xx"):
        context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": title})
    first, second = context_updates.drain_rca_context_updates(USER, session)
    run_card = {"id": "c1", "tool_name": "rca_context_update", "output": "db-2 lag",
                "input": json.dumps({"update_ids": [first["id"]]})}
    with chats.cursor() as cursor:
        cursor.execute("UPDATE chat_sessions SET messages = %s::jsonb WHERE id = %s",
                       (json.dumps([{"sender": "bot", "text": "", "toolCalls": [run_card]}]), session))

    task._update_session_status(session, "failed", user_id=USER)

    assert [card["id"] for card in _cards(chats, session)] == ["c1", f"rca_context_update_{second['id']}"]
    assert redis.lists == {}


def test_an_alert_queued_without_an_id_that_the_run_showed_is_not_saved_again(chats, redis, task):
    session = _chat_in_progress(chats, [])
    redis.rpush(f"rca_context_updates:{USER}:{session}", json.dumps({"source": "datadog", "payload": {"title": "old"}}))
    [read] = context_updates.drain_rca_context_updates(USER, session)
    card = context_updates._card_for(read)
    run_card = {"id": card["tool_call_id"], "tool_name": "rca_context_update", "output": card["content"],
                "input": json.dumps({"update_ids": card["update_ids"]})}
    with chats.cursor() as cursor:
        cursor.execute("UPDATE chat_sessions SET messages = %s::jsonb WHERE id = %s",
                       (json.dumps([{"sender": "bot", "text": "", "toolCalls": [run_card]}]), session))

    task._update_session_status(session, "completed", user_id=USER)

    assert _cards(chats, session) == [run_card]
    assert redis.lists == {}


def test_what_reads_as_a_secret_in_an_alert_is_masked_in_the_chat(chats, redis, task):
    """As in the card a run saves with its own messages."""
    session = _chat_in_progress(chats, [])
    token = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": "deploy failed", "body": token})

    task._update_session_status(session, "completed", user_id=USER)

    [card] = _cards(chats, session)
    assert "deploy failed" in card["output"]
    assert token not in json.dumps(_messages(chats, session))


def test_an_alert_is_saved_as_it_is_when_it_cannot_be_redacted(monkeypatch):
    import utils.security.output_redaction as output_redaction

    def _broken(text):
        raise RuntimeError("rules did not load")

    monkeypatch.setattr(output_redaction, "redact", _broken)

    assert context_updates._redacted("db-2 lag") == "db-2 lag"


def _alert_card(*ids, text=""):
    return {"sender": "bot", "text": text,
            "toolCalls": [{"tool_name": "rca_context_update", "input": json.dumps({"update_ids": list(ids)})}]}


def test_a_run_does_not_bring_a_card_for_an_alert_the_chat_already_shows():
    """Another run ended in the chat meanwhile, and its end saved what this run had read."""
    answer = {"sender": "bot", "text": "db-2", "toolCalls": [{"tool_name": "cloud_exec"}]}
    old_card = {"sender": "bot", "text": "", "toolCalls": [{"tool_name": "rca_context_update", "input": "{}"}]}
    turn = [{"sender": "user", "text": "why?"}, _alert_card("a"), answer, _alert_card("b"), old_card,
            _alert_card("a", text="said beside it")]

    kept = context_updates.cards_not_in_chat([_alert_card("a"), "not a message"], turn)

    assert kept == [turn[0], answer, _alert_card("b"), old_card, turn[5]]
    assert context_updates.cards_not_in_chat([], turn) == turn


def test_an_alert_saved_and_left_in_redis_is_only_removed_the_next_time(chats, redis, task):
    session = _chat_in_progress(chats, [])
    context_updates.enqueue_rca_context_update(USER, session, "datadog", {"title": "db-2 lag"})
    redis.fail.add("lrem")
    task._update_session_status(session, "completed", user_id=USER)
    assert len(_cards(chats, session)) == 1
    assert redis.lists

    redis.fail.clear()
    assert context_updates.save_queued_updates(USER, session) == 1

    assert len(_cards(chats, session)) == 1
    assert redis.lists == {}


@pytest.mark.parametrize("card_input", ["not json", "[1]", json.dumps({"update_ids": "x"}), None, {"update_ids": [7]}])
def test_a_card_that_names_no_alert_hides_none(card_input):
    messages = ["text", {"toolCalls": "x"}, {"toolCalls": ["x", {"tool_name": "cloud_exec", "input": "{}"},
                                                         {"tool_name": "rca_context_update", "input": card_input}]}]

    assert context_updates._update_ids_in(messages) == set()


def test_the_cards_of_a_chat_name_the_alerts_they_show():
    messages = [{"toolCalls": [{"tool_name": "rca_context_update", "input": json.dumps({"update_ids": ["a", "b"]})}]},
                {"toolCalls": [{"tool_name": "rca_context_update", "input": {"update_ids": ["c"]}}]}]

    assert context_updates._update_ids_in(messages) == {"a", "b", "c"}


def _card():
    return {"sender": "bot", "text": "", "toolCalls": [{"tool_name": "rca_context_update", "output": "alert"}]}


ANSWER = {"sender": "bot", "text": "db-2 is the cause", "toolCalls": [{"tool_name": "cloud_exec"}]}


@pytest.mark.parametrize("this_turn", [True, False])
def test_an_alert_saved_after_the_answer_is_not_taken_for_the_answer(task, this_turn):
    messages = [{"sender": "user", "text": "why?"}, ANSWER, _card(), _card()]

    assert task._newest_answer(messages, this_turn) == "db-2 is the cause"


def test_an_alert_card_alone_is_no_answer_for_this_turn(task):
    messages = [ANSWER, {"sender": "user", "text": "and now?"}, _card()]

    assert task._newest_answer(messages, True) is None
    assert task._newest_answer(messages, False) == "db-2 is the cause"


@pytest.mark.parametrize("message", [
    {"sender": "bot", "text": "", "toolCalls": [{"tool_name": "cloud_exec"}]},                     # a step, not an alert
    {"sender": "bot", "text": "", "toolCalls": [{"tool_name": "rca_context_update"}, {"tool_name": "cloud_exec"}]},
    {"sender": "bot", "text": "", "toolCalls": []},
    {"sender": "bot", "text": ""},
])
def test_a_run_that_ended_without_text_still_has_no_answer(task, message):
    assert task._newest_answer([ANSWER, {"sender": "user", "text": "q"}, message], False) is None


@pytest.mark.parametrize("stored, messages", [
    (None, []),
    ([{"sender": "bot"}], [{"sender": "bot"}]),
    ('[{"sender": "bot"}]', [{"sender": "bot"}]),   # a driver that hands the column back as text
    ("[{not json", []),
])
def test_a_chats_messages_are_read_as_a_list_whatever_the_column_held(stored, messages):
    assert context_updates._stored_messages(stored, "sess-1") == messages
