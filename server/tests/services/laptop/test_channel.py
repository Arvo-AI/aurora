"""Commands reach a laptop through a queue it polls, and only its own answers count."""

import json

import pytest

from services.laptop import channel
from tests.services.laptop.fakes import FakeRedis


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(channel, "get_redis_client", lambda: client)
    return client


def _laptop_answers(redis, install_id, **result):
    """Stand in for the CLI: on the next wait, take what is queued and answer it."""
    def step():
        redis.on_wait = None
        for command in channel.next_commands(install_id):
            channel.post_result(install_id, {"id": command["id"], **result})
    redis.on_wait = step


def test_a_command_goes_out_and_its_result_comes_back(redis):
    _laptop_answers(redis, "laptop-1", exit_code=0, stdout="ok", stderr="")

    result = channel.dispatch("laptop-1", ["aws", "s3", "ls"], 30)

    assert result["exit_code"] == 0
    assert result["stdout"] == "ok"


def test_the_laptop_is_handed_the_argument_list_unchanged(redis):
    seen = []

    def step():
        redis.on_wait = None
        seen.extend(channel.next_commands("laptop-1"))
        channel.post_result("laptop-1", {"id": seen[0]["id"], "exit_code": 0})
    redis.on_wait = step

    channel.dispatch("laptop-1", ["kubectl", "get", "pods", "-l", "app=a b"], 45)

    assert seen[0]["argv"] == ["kubectl", "get", "pods", "-l", "app=a b"]
    assert seen[0]["timeout_s"] == 45


def test_nobody_polling_is_reported_as_unavailable_and_the_command_is_withdrawn(redis):
    with pytest.raises(channel.LaptopUnavailable):
        channel.dispatch("laptop-1", ["aws", "s3", "ls"], 30)

    assert channel.next_commands("laptop-1") == []


def test_a_laptop_that_takes_a_command_and_never_answers_is_a_timeout(redis):
    def step():
        redis.on_wait = None
        channel.next_commands("laptop-1")
    redis.on_wait = step

    with pytest.raises(channel.LaptopTimeout):
        channel.dispatch("laptop-1", ["aws", "s3", "ls"], 5)


def test_a_command_that_waited_too_long_is_dropped_not_run(redis, monkeypatch):
    redis.rpush("laptop:q:laptop-1", json.dumps({
        "id": "a" * 32, "argv": ["aws", "s3", "ls"], "timeout_s": 5, "expires_at": 1,
    }))

    assert channel.next_commands("laptop-1") == []
    # Whoever queued it is told, instead of waiting out its timeout.
    assert json.loads(redis.lpop("laptop:r:" + "a" * 32)) == {"dropped": True}


def test_another_laptop_cannot_answer_a_command_it_was_not_given(redis):
    redis.rpush("laptop:q:laptop-1", json.dumps({
        "id": "b" * 32, "argv": ["aws", "s3", "ls"], "timeout_s": 5, "expires_at": 10 ** 12,
    }))
    channel.next_commands("laptop-1")

    assert channel.post_result("laptop-2", {"id": "b" * 32, "exit_code": 0, "stdout": "forged"}) is False
    assert redis.lpop("laptop:r:" + "b" * 32) is None
    assert channel.post_result("laptop-1", {"id": "b" * 32, "exit_code": 0, "stdout": "real"}) is True


def test_a_result_for_an_unknown_command_is_ignored(redis):
    assert channel.post_result("laptop-1", {"id": "c" * 32, "exit_code": 0}) is False
    assert channel.post_result("laptop-1", {"id": "short"}) is False
    assert channel.post_result("laptop-1", "not a dict") is False


def test_oversized_output_is_cut_and_marked(redis):
    redis.rpush("laptop:q:laptop-1", json.dumps({
        "id": "d" * 32, "argv": ["aws", "s3", "ls"], "timeout_s": 5, "expires_at": 10 ** 12,
    }))
    channel.next_commands("laptop-1")

    channel.post_result("laptop-1", {
        "id": "d" * 32, "exit_code": 0, "stdout": "x" * (channel.MAX_OUTPUT_BYTES + 10),
    })

    stored = json.loads(redis.lpop("laptop:r:" + "d" * 32))
    assert len(stored["stdout"]) == channel.MAX_OUTPUT_BYTES
    assert stored["truncated"] is True


def test_a_poll_marks_the_laptop_live_and_says_when_it_just_arrived(redis):
    assert channel.is_live("laptop-1") is False
    assert channel.mark_live("laptop-1") is True
    assert channel.mark_live("laptop-1") is False
    assert channel.live_ids(["laptop-1", "laptop-2"]) == {"laptop-1"}


def test_the_laptop_polls_faster_while_commands_are_flowing(redis):
    assert channel.poll_interval_ms("laptop-1") == channel.POLL_IDLE_MS
    with pytest.raises(channel.LaptopUnavailable):
        channel.dispatch("laptop-1", ["aws", "s3", "ls"], 5)
    assert channel.poll_interval_ms("laptop-1") == channel.POLL_HOT_MS


def test_no_redis_means_no_laptop(monkeypatch):
    monkeypatch.setattr(channel, "get_redis_client", lambda: None)
    assert channel.live_ids(["a"]) == set()
    assert channel.next_commands("a") == []
    with pytest.raises(channel.LaptopUnavailable):
        channel.dispatch("a", ["aws", "s3", "ls"], 5)
