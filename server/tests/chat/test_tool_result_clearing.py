"""Old tool results are cleared before a request reaches its model's price step, in a way the model accepts."""

from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from chat.backend.agent.utils.cache_control import price_step
from chat.backend.agent.utils.tool_result_clearing import (
    KEPT_TOOLS, ToolResultClearing, clearing_for_run, stub_for,
)

BIG = "x" * 4000  # counted as dense tool output: 2,500 tokens
TURN = 2_600      # one call and its result
FIXED = 40_000    # system prompt and tool schemas: in the provider's count, not in the messages


def _signed(text, call_id, tool="cloud_exec", prompt_tokens=None, calls=1):
    usage = prompt_tokens and {"input_tokens": prompt_tokens, "output_tokens": 50, "total_tokens": prompt_tokens + 50}
    ids = [call_id] if calls == 1 else [f"{call_id}-{k}" for k in range(calls)]
    return AIMessage(
        id=f"ai-{call_id}",
        content=[{"type": "thinking", "thinking": "hm", "signature": "sig"}, {"type": "text", "text": text}],
        tool_calls=[{"id": i, "name": tool, "args": {}} for i in ids],
        usage_metadata=usage or None,
    )


def _conversation(turns, tool="cloud_exec", size=BIG, counted=True):
    """``turns`` calls and results; each answer reports the size of the request it answered."""
    messages = [HumanMessage(content="ALERT", id="h")]
    for n in range(turns):
        messages.append(_signed(f"note {n}", f"c{n}", tool, counted and FIXED + n * TURN))
        messages.append(ToolMessage(content=f"{n}:{size}", tool_call_id=f"c{n}", name=tool))
    return messages


def _results(messages):
    return [m for m in messages if isinstance(m, ToolMessage)]


def _has_signed_thinking(message):
    return any(isinstance(b, dict) and b.get("signature") for b in message.content)


def _clearing(step=93_750, **kwargs):
    return ToolResultClearing(step, **kwargs)   # clears at 90,000, down to 75,000 or less


def test_only_a_model_with_a_price_step_has_one():
    assert price_step("anthropic/claude-haiku-5.5") == (100_000, 5)
    assert price_step("bedrock/us.anthropic.claude-haiku-5-5-20261001-v1:0") == (100_000, 5)
    assert price_step("anthropic/claude-sonnet-5") is None
    assert price_step("") is None


def test_the_request_is_sized_by_the_providers_count_plus_what_came_after():
    messages = _conversation(3)
    # The last answer was to a request of 45,200 tokens and wrote 50; one result of ~2,500 followed
    assert 47_700 < _clearing().request_tokens(messages) < 47_900
    # No count yet, or a provider that reports none: nothing is known, nothing is cleared
    assert _clearing().request_tokens(messages[:1]) is None
    uncounted = _conversation(40, counted=False)
    assert _clearing(step=10).apply(uncounted) == uncounted


def test_a_tool_result_is_sized_as_dense_text():
    # Command output measures 1.65 to 2.5 characters per token, not the 4 of prose
    counted = [_signed("n", "c0", prompt_tokens=1000), ToolMessage(content="x" * 16_000, tool_call_id="c0")]
    assert _clearing().request_tokens(counted) >= 1050 + 10_000


def test_under_the_step_nothing_changes():
    messages = _conversation(19)        # the next request is about 89,400 tokens
    clearing = _clearing()
    assert clearing.apply(messages) == messages
    assert clearing.batches == 0


def test_a_batch_keeps_order_pairs_and_recent_results():
    messages = _conversation(20)        # the next request is about 92,000 tokens
    clearing = _clearing(keep_recent=6)
    out = clearing.apply(messages)
    assert len(out) == len(messages)
    assert [type(m) for m in out] == [type(m) for m in messages]
    assert [m.tool_call_id for m in _results(out)] == [m.tool_call_id for m in _results(messages)]
    results = _results(out)
    assert all(m.content.startswith("[This result of cloud_exec (4,00") for m in results[:-6])
    assert [m.content for m in results[-6:]] == [m.content for m in _results(messages)[-6:]]
    # The note says the result was read, that what was written about it stands, and how to get it back.
    # None of the result itself is left to compare those notes with.
    assert "xxx" not in results[0].content
    assert "Run the call again" in results[0].content
    assert "still stands" in results[0].content
    # Nothing in the run's own state was touched
    assert all(m.content.endswith(BIG) for m in _results(messages))


def test_thinking_signed_before_a_batch_is_sent_without_its_signature_blocks():
    clearing = _clearing()
    messages = _conversation(20)
    # Nothing cleared yet: every message is sent as it was written
    assert all(_has_signed_thinking(m) for m in clearing.apply(_conversation(3)) if isinstance(m, AIMessage))
    out = clearing.apply(messages)
    assert any("was cleared" in m.content for m in _results(out))
    # Signed for the results as they were: with the signature the request can be refused.
    # The text and the tool calls of those turns stay.
    before = [m for m in out if isinstance(m, AIMessage)]
    assert not any(_has_signed_thinking(m) for m in before)
    assert all(m.tool_calls and m.content == [{"type": "text", "text": f"note {n}"}] for n, m in enumerate(before))
    assert all(_has_signed_thinking(m) for m in messages if isinstance(m, AIMessage))   # the run's own messages are not changed
    # What the model writes after the batch is sent as written, on this turn and the next
    messages += [_signed("note 20", "c20", prompt_tokens=58_000), ToolMessage(content="ok", tool_call_id="c20")]
    out = clearing.apply(messages)
    assert [_has_signed_thinking(m) for m in out if isinstance(m, AIMessage)] == [False] * 20 + [True]
    assert [m.content for m in clearing.apply(messages)] == [m.content for m in out]


def test_a_result_the_model_has_not_read_yet_is_never_cleared():
    messages = _conversation(12)
    # Eight calls in one turn: their results follow the last assistant message
    messages.append(_signed("eight at once", "p", prompt_tokens=80_000, calls=8))
    messages += [ToolMessage(content=f"new {k}:{BIG}", tool_call_id=f"p-{k}", name="cloud_exec") for k in range(8)]
    clearing = _clearing(keep_recent=6)
    out = _results(clearing.apply(messages))
    assert clearing.batches == 1
    assert all("was cleared" in m.content for m in out[:12])
    # Two of the eight are older than the six newest, and are kept all the same
    assert [m.content for m in out[12:]] == [m.content for m in _results(messages)[12:]]


def test_cleared_results_stay_cleared_and_the_next_turn_does_not_clear_again():
    clearing = _clearing(keep_recent=6)
    messages = _conversation(20)
    first = clearing.apply(messages)
    # The cleared request has not been answered yet (a retry): the last count is from before the batch
    assert [m.content for m in clearing.apply(messages)] == [m.content for m in first]
    assert clearing.batches == 1
    # Its answer reports the smaller request; the prefix sent is byte-identical from here on
    messages += [_signed("note 20", "c20", prompt_tokens=58_000),
                 ToolMessage(content=BIG, tool_call_id="c20", name="cloud_exec")]
    second = clearing.apply(messages)
    assert clearing.batches == 1
    assert [m.content for m in second[:len(first)]] == [m.content for m in first]
    assert second[-1].content == BIG


def test_a_batch_that_would_not_leave_room_under_the_step_is_not_made(caplog):
    clearing = _clearing(keep_recent=6)
    messages = _conversation(20)
    first = clearing.apply(messages)
    # At the step again. Clearing all but the two newest read results would save
    # about 14,000 tokens of 99,500: the next turn would be back at the step, and
    # rewriting the cache every turn costs more than the higher rate.
    for n in (20, 21):
        messages += [_signed(f"note {n}", f"c{n}", prompt_tokens=97_000),
                     ToolMessage(content=BIG, tool_call_id=f"c{n}", name="cloud_exec")]
    with caplog.at_level("INFO"):
        assert [m.content for m in clearing.apply(messages)[:len(first)]] == [m.content for m in first]
        clearing.apply(messages)
    assert clearing.batches == 1
    # The log says so, once for the run
    assert caplog.text.count("nothing cleared") == 1
    # With enough read results to clear, it is cleared once more
    for n in range(22, 31):
        messages += [_signed(f"note {n}", f"c{n}", prompt_tokens=97_000 + n),
                     ToolMessage(content=BIG, tool_call_id=f"c{n}", name="cloud_exec")]
    third = clearing.apply(messages)
    assert clearing.batches == 2
    assert "was cleared" in _results(third)[-7].content
    assert _results(third)[-6].content.endswith(BIG)


def test_fewer_recent_results_are_kept_when_that_is_what_it_takes():
    # Six newest results of 10,000 tokens each: keeping all six leaves the request at the step
    messages = _conversation(8)
    for n in range(8, 14):
        messages += [_signed(f"note {n}", f"c{n}", prompt_tokens=60_000 + (n - 8) * 10_000),
                     ToolMessage(content="y" * 16_000, tool_call_id=f"c{n}", name="cloud_exec")]
    clearing = _clearing(keep_recent=6)
    out = _results(clearing.apply(messages))
    assert clearing.batches == 1
    kept = [m for m in out if "was cleared" not in m.content]
    assert 2 <= len(kept) < 6
    assert kept == _results(messages)[-len(kept):]


def test_messages_without_ids_are_still_told_apart_between_turns():
    messages = _conversation(20)
    for m in messages:
        m.id = None
    clearing = _clearing()
    first = clearing.apply(messages)
    assert clearing.batches == 1
    # The same message objects come back next turn, as the agent's state holds them
    messages += [_signed("note 20", "c20", prompt_tokens=58_000),
                 ToolMessage(content=BIG, tool_call_id="c20", name="cloud_exec")]
    messages[-2].id = None
    assert [m.content for m in clearing.apply(messages)[:len(first)]] == [m.content for m in first]
    assert clearing.batches == 1
    # An answer written after the batch reports the request as it is now: at the step
    # again with enough read results to clear, a second batch is made
    for n in range(21, 31):
        messages += [_signed(f"note {n}", f"c{n}", prompt_tokens=97_000 + n),
                     ToolMessage(content=BIG, tool_call_id=f"c{n}", name="cloud_exec")]
        messages[-2].id = None
    clearing.apply(messages)
    assert clearing.batches == 2


def test_a_retry_after_a_batch_sizes_the_request_as_cleared():
    # Eight older results, then six of 4,500 tokens; the request is at about 92,000
    messages = _conversation(8)
    for n in range(8, 14):
        messages += [_signed(f"note {n}", f"c{n}", prompt_tokens=64_400 + (n - 8) * 4_600),
                     ToolMessage(content="y" * 7_200, tool_call_id=f"c{n}", name="cloud_exec")]
    clearing = _clearing(keep_recent=6)
    first = clearing.apply(messages)
    assert clearing.batches == 1
    assert sum("was cleared" in m.content for m in _results(first)) == 8
    # The same turn again, its messages loaded afresh: the last count is from before
    # the batch, and what the batch saved is taken off it. Counted whole, the request
    # would look as if it were still at the step and lose four more results.
    again = clearing.apply([m.model_copy() for m in messages])
    assert clearing.batches == 1
    assert [m.content for m in again] == [m.content for m in first]


def test_short_results_and_fetched_guidance_are_kept():
    messages = _conversation(20, size="ok")
    clearing = _clearing(step=100, keep_recent=2)
    assert clearing.apply(messages) == messages
    assert clearing.batches == 0
    for tool in KEPT_TOOLS:
        skills = _conversation(20, tool=tool)
        assert _clearing(step=100, keep_recent=2).apply(skills) == skills


def test_what_replaces_a_result_is_the_same_every_time_and_reads_block_content():
    message = ToolMessage(content=[{"type": "text", "text": BIG}], tool_call_id="c", name=None)
    again = ToolMessage(content=BIG, tool_call_id="c", name=None)
    assert stub_for(message) == stub_for(again)
    assert "a tool" in stub_for(message)
    assert "4,000 characters" in stub_for(message)
    assert len(stub_for(message)) < 400


def _state(source="datadog"):
    return SimpleNamespace(is_background=True, incident_id="i", session_id="s",
                           rca_context={"source": source, "trigger_metadata": {"source": source}})


HAIKU = "anthropic/claude-haiku-5.5"


def test_only_an_alert_investigation_on_a_stepped_model_with_the_switch_on_gets_a_clearer(monkeypatch):
    monkeypatch.delenv("RCA_UNDER_PRICE_STEP", raising=False)
    assert clearing_for_run(_state(), HAIKU, routed=False) is None
    monkeypatch.setenv("RCA_UNDER_PRICE_STEP", "true")
    clearing = clearing_for_run(_state(), HAIKU, routed=False)
    assert isinstance(clearing, ToolResultClearing)
    assert (clearing.clear_at_tokens, clearing.clear_down_to_tokens) == (96_000, 80_000)
    assert clearing_for_run(_state(), "anthropic/claude-sonnet-5", routed=False) is None   # nothing to stay under
    assert clearing_for_run(_state("slack"), HAIKU, routed=False) is None
    assert clearing_for_run(_state(), HAIKU, routed=True) is None


def _middleware(monkeypatch, clearing):
    """The context middleware as the agent runs it, with ``clearing`` decided for the run."""
    import asyncio

    from tests.chat.test_signed_thinking_prefix import _LANGCHAIN, _Request, _load

    module = _load("middleware/context_trim", monkeypatch, {
        **_LANGCHAIN,
        "utils.cloud.cloud_utils": {"get_state_context": lambda: None},
        "chat.background.context_updates": {"apply_rca_context_updates": lambda state: None},
    })
    monkeypatch.setattr(module, "clearing_for_run", clearing)
    middleware = module.ContextSafetyMiddleware(HAIKU)

    async def handler(request):
        return request.messages

    return lambda messages: asyncio.run(middleware.awrap_model_call(_Request(messages), handler))


def test_the_agent_sends_the_cleared_conversation(monkeypatch):
    decided = []

    def clearing(state, model_name, routed):
        decided.append((model_name, routed))
        return _clearing()

    send = _middleware(monkeypatch, clearing)
    messages = _conversation(20)
    sent = send(messages)
    assert sum("was cleared" in m.content for m in _results(sent)) == 14
    assert not any(_has_signed_thinking(m) for m in sent if isinstance(m, AIMessage))
    assert [m.content for m in send(messages)] == [m.content for m in sent]
    # Decided once for the run, for its model
    assert decided == [(HAIKU, False)]


def test_a_failure_to_clear_sends_the_whole_conversation(monkeypatch):
    def broken(state, model_name, routed):
        raise RuntimeError("no switch")

    messages = _conversation(20)
    assert _middleware(monkeypatch, broken)(messages) == messages
