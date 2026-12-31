"""Slack "Thinking…" placeholder gets live, clearly-tentative progress edits.

Pins the contract that matters to a reader in Slack: the note is labelled as
in-progress, shows elapsed time / running tool / latest sentence, and stops
editing before the final answer is written to the same message.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture(scope="module")
def bg():
    """chat.background imports task.py, which builds a Redis client at import; stub it."""
    import utils.cache.redis_client as redis_client

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(redis_client, "get_redis_client", MagicMock)
        mp.delitem(sys.modules, "chat.background.task", raising=False)
        import chat.background.task as task
        from chat.background import slack_progress as sp
        from chat.background.background_websocket import BackgroundWebSocket

        yield SimpleNamespace(task=task, sp=sp, BackgroundWebSocket=BackgroundWebSocket)

    # The import above cached a Redis-stubbed module; drop it if it's still ours
    if sys.modules.get("chat.background.task") is task:
        sys.modules.pop("chat.background.task", None)


# ---------------------------------------------------------------------------
# Pure formatting
# ---------------------------------------------------------------------------

def test_format_elapsed(bg):
    assert bg.sp.format_elapsed(5) == "5s"
    assert bg.sp.format_elapsed(65) == "1m 05s"
    assert bg.sp.format_elapsed(3725) == "1h 02m"


def test_latest_thought_drops_unfinished_fragment_and_markdown(bg):
    buffer = "## Plan\n\nBatch **1** worked. Next is `batch 2` (22 clusters). Now I will che"
    assert bg.sp.latest_thought(buffer) == "Batch 1 worked. Next is batch 2 (22 clusters)."


def test_latest_thought_keeps_only_fragment_when_nothing_else(bg):
    assert bg.sp.latest_thought("Checking the first cluster") == "Checking the first cluster"


def test_latest_thought_caps_length_with_most_recent_sentences(bg):
    buffer = " ".join(f"Sentence number {i} is here." for i in range(40))
    thought = bg.sp.latest_thought(buffer, max_chars=80)
    assert len(thought) <= 80
    assert thought.endswith("Sentence number 39 is here.")


def test_describe_tool_is_name_only(bg):
    secret = "AKIA" + "ABCDEFGHIJKLMNOP"
    desc = bg.sp.describe_tool("cloud_exec", {"command": f"kubectl logs `pod` && echo {secret}"})
    assert desc == "`cloud_exec`"
    assert secret not in desc
    assert bg.sp.describe_tool("search_memory", {"query_vector": [1, 2]}) == "`search_memory`"


def test_slack_markup_is_escaped_in_thought(bg):
    assert bg.sp.latest_thought("Pods <api> & <web> are down.") == "Pods &lt;api&gt; &amp; &lt;web&gt; are down."


def test_render_progress_note_shows_elapsed_tools_and_thought(bg):
    note = bg.sp.render_progress_note(
        elapsed_seconds=380,
        completed_tool_calls=12,
        running_tool="`cloud_exec` — `kubectl get pods`",
        thought="Batch 1 worked.",
    )
    assert "6m 20s elapsed" in note
    assert "12 tool calls so far" in note
    assert "*Currently running:* `cloud_exec` — `kubectl get pods`" in note
    assert "> Batch 1 worked." in note


def test_render_progress_note_omits_empty_sections(bg):
    note = bg.sp.render_progress_note(elapsed_seconds=12, completed_tool_calls=0, running_tool=None, thought="")
    assert "Currently running" not in note
    assert "Latest thought" not in note
    assert "tool call" not in note


def test_progress_interval_env_and_floor(bg, monkeypatch):
    monkeypatch.delenv("SLACK_PROGRESS_UPDATE_INTERVAL_SECONDS", raising=False)
    assert bg.sp.progress_interval_seconds() == bg.sp.DEFAULT_INTERVAL_SECONDS
    monkeypatch.setenv("SLACK_PROGRESS_UPDATE_INTERVAL_SECONDS", "2")
    assert bg.sp.progress_interval_seconds() == 10.0
    monkeypatch.setenv("SLACK_PROGRESS_UPDATE_INTERVAL_SECONDS", "garbage")
    assert bg.sp.progress_interval_seconds() == bg.sp.DEFAULT_INTERVAL_SECONDS
    monkeypatch.setenv("SLACK_PROGRESS_UPDATE_INTERVAL_SECONDS", "nan")
    assert bg.sp.progress_interval_seconds() == bg.sp.DEFAULT_INTERVAL_SECONDS
    monkeypatch.setenv("SLACK_PROGRESS_UPDATE_INTERVAL_SECONDS", "inf")
    assert bg.sp.progress_interval_seconds() == bg.sp.DEFAULT_INTERVAL_SECONDS


# ---------------------------------------------------------------------------
# Reporter wiring
# ---------------------------------------------------------------------------

def _capture(running=(), completed=0):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        lock=threading.Lock(),
        current_tool_calls={
            f"id{i}": {"tool_name": name, "input": inp, "start_time": now}
            for i, (name, inp) in enumerate(running)
        },
        tool_history=[{"completed_at": "x"} for _ in range(completed)] + [{"completed_at": None}],
    )


def _reporter(bg, capture=None, interval=0.01):
    wf = SimpleNamespace(tool_capture=capture)
    return bg.sp.SlackProgressReporter(
        user_id="uid-test", channel="C000", message_ts="1.0", workflow=wf, interval_seconds=interval
    )


def test_observe_collects_only_streamed_text_frames(bg):
    r = _reporter(bg)
    r.observe(json.dumps({"type": "message", "data": {"text": "First sentence. ", "is_chunk": True}}))
    r.observe({"type": "message", "data": {"text": "Second one."}})
    r.observe({"type": "tool_call", "data": {"tool_name": "cloud_exec"}})
    r.observe({"type": "usage_update", "data": {"output_chunks": 3}})
    r.observe("not json")
    assert bg.sp.latest_thought(r._text_buffer) == "First sentence. Second one."


def test_tool_call_frame_separates_thoughts_across_messages(bg):
    r = _reporter(bg)
    r.observe({"type": "message", "data": {"text": "Done with clusters (22)."}})
    r.observe({"type": "tool_call", "data": {"tool_name": "cloud_exec"}})
    r.observe({"type": "message", "data": {"text": "Checking batch 2."}})
    # Without a separator the two would fuse and the cap couldn't isolate the newest sentence
    assert bg.sp.latest_thought(r._text_buffer, max_chars=20) == "Checking batch 2."


def test_snapshot_reads_running_tool_and_history_from_capture(bg):
    cap = _capture(running=[("cloud_exec", {"command": "kubectl get pods -A"})], completed=4)
    r = _reporter(bg, cap)
    r.observe({"type": "message", "data": {"text": "Pulling pod list now."}})
    note = r.snapshot()
    assert "4 tool calls so far" in note
    assert "*Currently running:* `cloud_exec`" in note
    assert "kubectl get pods" not in note
    assert "> Pulling pod list now." in note


def test_snapshot_redacts_secrets_in_running_command(bg):
    token = "AKIA" + "ABCDEFGHIJKLMNOP"  # AWS access key id shape
    cap = _capture(running=[("cloud_exec", {"command": f"aws sts get-caller-identity --key {token}"})])
    note = _reporter(bg, cap).snapshot()
    assert token not in note
    assert "*Currently running:* `cloud_exec`" in note


def test_snapshot_survives_missing_capture(bg):
    note = _reporter(bg, capture=None).snapshot()
    assert "elapsed" in note


def test_run_edits_placeholder_until_stopped_and_never_after(bg):
    r = _reporter(bg, _capture())
    sent = []
    budgets = []

    class _Client:
        def update_message(self, channel, ts, text, **kw):
            sent.append((channel, ts, text))
            budgets.append(kw)

    r._client = _Client()

    async def scenario():
        task = asyncio.create_task(r.run())
        await asyncio.sleep(0.06)
        r.stop()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "stop() must make run() exit promptly"
        count = len(sent)
        await asyncio.sleep(0.03)
        return count

    count = asyncio.run(scenario())
    assert count >= 2
    assert len(sent) == count, "no edits may land after stop() returns"
    assert all(c == "C000" and ts == "1.0" for c, ts, _ in sent)
    assert "elapsed" in sent[-1][2]
    assert r.updates_sent == count
    # A slow Slack must not hold up the final answer
    assert all(b == {"timeout": 10, "max_retries": 0} for b in budgets)


def test_run_gives_up_after_consecutive_failures(bg):
    r = _reporter(bg)
    calls = []

    class _Client:
        def update_message(self, **kw):
            calls.append(kw)
            raise RuntimeError("message_not_found")

    r._client = _Client()
    asyncio.run(asyncio.wait_for(r.run(), timeout=2))
    assert len(calls) == bg.sp._MAX_CONSECUTIVE_FAILURES
    assert r.updates_sent == 0


def test_stop_before_run_returns_immediately(bg):
    r = _reporter(bg)
    r.stop()
    asyncio.run(asyncio.wait_for(r.run(), timeout=1))


def test_background_websocket_forwards_frames_and_swallows_observer_errors(bg):
    seen = []

    def observer(frame):
        seen.append(frame)
        raise ValueError("boom")

    ws = bg.BackgroundWebSocket(on_message=observer)
    asyncio.run(ws.send('{"type":"message"}'))
    asyncio.run(bg.BackgroundWebSocket().send("ignored"))
    assert seen == ['{"type":"message"}']


# ---------------------------------------------------------------------------
# Task-side gate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "meta, expect",
    [
        ({"source": "slack", "channel": "C1", "thinking_message_ts": "1.2"}, True),
        # slack_button keeps its "Executing: ..." placeholder
        ({"source": "slack_button", "channel": "C1", "thinking_message_ts": "1.2"}, False),
        ({"source": "slack", "channel": "C1"}, False),
        ({"source": "google_chat", "channel": "C1", "thinking_message_ts": "1.2"}, False),
        ({"source": "grafana"}, False),
        (None, False),
    ],
)
def test_build_reporter_only_for_slack_turns_with_placeholder(bg, monkeypatch, meta, expect):
    monkeypatch.delenv("SLACK_PROGRESS_UPDATES_ENABLED", raising=False)
    reporter = bg.task._build_slack_progress_reporter("uid-test", meta, wf=None)
    assert (reporter is not None) is expect


def test_build_reporter_respects_kill_switch(bg, monkeypatch):
    monkeypatch.setenv("SLACK_PROGRESS_UPDATES_ENABLED", "false")
    meta = {"source": "slack", "channel": "C1", "thinking_message_ts": "1.2"}
    assert bg.task._build_slack_progress_reporter("uid-test", meta, wf=None) is None


def test_a_question_by_text_gets_one_note_then_typing_dots_and_nothing_after_stop(bg, monkeypatch):
    from utils.notifications import text_service, text_turns

    shown = []
    monkeypatch.setattr(text_service, "send_text", lambda phone, body: shown.append((phone, body)) or True)
    monkeypatch.setattr(text_service, "show_typing", lambda chat: shown.append(chat))
    monkeypatch.setattr(text_turns, "_still_theirs", lambda question: question == {"phone": "+1", "user_id": "u"})

    def ticks(user_id):
        shown.clear()
        reporter = bg.task._build_slack_progress_reporter(user_id, {"source": "text", "phone": "+1", "chat_id": "c"}, None)
        assert reporter.interval == 45
        reporter.interval = 0.01

        async def scenario():
            run = asyncio.create_task(reporter.run())
            await asyncio.sleep(0.1)
            reporter.stop()
            await run

        asyncio.run(scenario())
        return list(shown)

    mine = ticks("u")
    assert mine[:3] == [("+1", text_service.STILL_LOOKING_TEXT), "c", "c"]
    assert set(mine[1:]) == {"c"}
    assert ticks("the-number-moved-on") == []
