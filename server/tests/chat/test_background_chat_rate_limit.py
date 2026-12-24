"""BACKGROUND_CHAT_RATE_LIMIT_MAX parsing and the 5-minute intake counter."""

from chat.intake_limit import (
    DEFAULT_MAX_REQUESTS,
    MAX_MAX_REQUESTS,
    MIN_MAX_REQUESTS,
    WINDOW_SECONDS,
    background_chat_has_room,
    background_chat_rate_limit_max,
    consume_background_chat_slot,
)


class _FakeRedis:
    def __init__(self):
        self.counts = {}
        self.ttls = {}
        self.expire_calls = []

    def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key, seconds):
        self.expire_calls.append((key, seconds))
        self.ttls[key] = seconds

    def ttl(self, key):
        return self.ttls.get(key, -1)

    def get(self, key):
        # Redis answers with text, not a number.
        return str(self.counts[key]).encode() if key in self.counts else None


def test_default_is_twenty_per_window(monkeypatch):
    monkeypatch.delenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", raising=False)
    assert background_chat_rate_limit_max() == DEFAULT_MAX_REQUESTS
    assert background_chat_rate_limit_max() == 20


def test_blank_uses_the_default(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "  ")
    assert background_chat_rate_limit_max() == 20


def test_custom_value(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", " 120 ")
    assert background_chat_rate_limit_max() == 120


def test_non_integer_falls_back(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "lots")
    assert background_chat_rate_limit_max() == 20


def test_below_minimum_is_clamped(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "0")
    assert background_chat_rate_limit_max() == MIN_MAX_REQUESTS
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "-5")
    assert background_chat_rate_limit_max() == 1


def test_above_maximum_is_clamped(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "999999")
    assert background_chat_rate_limit_max() == MAX_MAX_REQUESTS


def test_python_int_syntax(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "+90")
    assert background_chat_rate_limit_max() == 90
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "1_000")
    assert background_chat_rate_limit_max() == 1000


def test_window_allows_the_configured_cap_then_rejects(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "3")
    redis = _FakeRedis()
    assert consume_background_chat_slot("uid-a", redis) is True
    assert consume_background_chat_slot("uid-a", redis) is True
    assert consume_background_chat_slot("uid-a", redis) is True
    assert consume_background_chat_slot("uid-a", redis) is False
    # A different user does not share the counter.
    assert consume_background_chat_slot("uid-b", redis) is True


def test_ttl_is_set_only_on_the_first_hit(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "5")
    redis = _FakeRedis()
    consume_background_chat_slot("uid-a", redis)
    consume_background_chat_slot("uid-a", redis)
    assert redis.expire_calls == [("background_chat_rate_limit:uid-a", WINDOW_SECONDS)]
    assert WINDOW_SECONDS == 300


def test_asking_whether_there_is_room_takes_no_slot(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "2")
    redis = _FakeRedis()
    assert background_chat_has_room("user-1", redis) is True
    assert redis.counts == {}
    assert consume_background_chat_slot("user-1", redis) is True
    assert background_chat_has_room("user-1", redis) is True
    assert consume_background_chat_slot("user-1", redis) is True
    # At the cap: the next one to ask for a slot would be refused.
    assert background_chat_has_room("user-1", redis) is False
    assert background_chat_has_room("user-1", redis) is False
    assert redis.counts == {"background_chat_rate_limit:user-1": 2}
    # Another user has their own count.
    assert background_chat_has_room("user-2", redis) is True


def test_room_can_be_asked_for_with_slots_to_spare(monkeypatch):
    monkeypatch.setenv("BACKGROUND_CHAT_RATE_LIMIT_MAX", "4")
    redis = _FakeRedis()
    consume_background_chat_slot("user-1", redis)
    consume_background_chat_slot("user-1", redis)
    # 2 of 4 used: room for one more, and with one to spare, but not with two.
    assert background_chat_has_room("user-1", redis) is True
    assert background_chat_has_room("user-1", redis, keep=1) is True
    assert background_chat_has_room("user-1", redis, keep=2) is False
    assert redis.counts == {"background_chat_rate_limit:user-1": 2}
