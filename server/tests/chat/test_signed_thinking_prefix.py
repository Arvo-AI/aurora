"""Claude signs its thinking for the exact messages before it, and refuses a request in
which they changed. Within a run Aurora has to repeat what it already sent, or leave the
thinking out.
"""

import asyncio
import importlib.util
import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from chat.backend.agent.utils.message_content import without_signed_thinking

_AGENT = os.path.join(os.path.dirname(__file__), *[os.pardir] * 2, "chat", "backend", "agent")


class _Request:
    def __init__(self, messages, model=None, tool_choice=None):
        self.messages, self.model, self.tool_choice = messages, model, tool_choice

    def override(self, **changes):
        return _Request(**{**vars(self), **changes})


def _load(path, monkeypatch, stubs):
    """The module at chat/backend/agent/*path* on plain stand-ins: CI installs neither
    LangChain's agents nor most of what the agent imports."""
    for name, attrs in stubs.items():
        module = types.ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    name = "chat.backend.agent." + path.replace("/", ".") + "_under_test"
    spec = importlib.util.spec_from_file_location(name, os.path.join(_AGENT, f"{path}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LANGCHAIN = {
    "langchain": {}, "langchain.agents": {},
    "langchain.agents.middleware": {"AgentMiddleware": object},
    "langchain.agents.middleware.types": {"ModelRequest": object, "ModelResponse": object},
}


def _turn(n):
    """One model turn as Claude returns it, and its tool result."""
    return [
        AIMessage(id=f"ai{n}", tool_calls=[{"name": "look", "args": {}, "id": f"c{n}"}], content=[
            {"type": "thinking", "thinking": "", "signature": f"signed {n}"},
            {"type": "tool_use", "id": f"c{n}", "name": "look", "input": {}},
        ]),
        ToolMessage("41%", tool_call_id=f"c{n}", id=f"tool{n}"),
    ]


def _signed(messages):
    return [m.id for m in messages if isinstance(m, AIMessage) and without_signed_thinking(m.content) != m.content]


@pytest.fixture
def updates(monkeypatch):
    """send(messages) is one model call; an update queued in ``queue`` arrives with the next one."""
    queue = []
    module = _load("middleware/context_trim", monkeypatch, {
        **_LANGCHAIN,
        "utils.cloud.cloud_utils": {"get_state_context": lambda: None},
        "chat.background.context_updates": {
            "apply_rca_context_updates": lambda state: queue.pop(0) if queue else None},
    })
    middleware = module.ContextSafetyMiddleware("anthropic/claude-opus-5.5")

    async def handler(request):
        return request.messages

    return SimpleNamespace(
        queue=queue, middleware=middleware,
        send=lambda messages: asyncio.run(middleware.awrap_model_call(_Request(messages), handler)),
    )


def test_an_alert_update_stays_in_place_for_the_rest_of_the_run(updates):
    alert, first, second = HumanMessage("alert", id="h"), HumanMessage("related 1"), HumanMessage("related 2")
    run = [alert, *_turn(1)]
    updates.queue.append(first)
    sent = updates.send(run)
    assert sent == [*run, first]

    for n in (2, 3, 4):
        if n == 3:
            updates.queue.append(second)
        run = [*run, *_turn(n)]
        before, sent = sent, updates.send(run)
        assert sent[:len(before)] == before     # what Claude saw last time is still the start
    assert (sent.count(first), sent.count(second)) == (1, 1)


def test_a_conversation_that_never_had_the_update_gets_it_after_what_is_signed(updates):
    # A routed run: the alert arrives while the strong model reviews, and the review
    # sends the cheap model back to a conversation it already signed.
    gather = [HumanMessage("alert", id="h"), *_turn(1)]
    updates.send(gather)
    update = HumanMessage("related")
    updates.queue.append(update)
    review = [HumanMessage("the evidence so far")]
    assert updates.send(review) == [*review, update]

    gather = [*gather, HumanMessage("check the disk too")]
    sent = updates.send(gather)
    assert sent == [*gather, update]
    gather = [*gather, *_turn(2)]
    assert updates.send(gather)[:len(sent)] == sent
    assert updates.send([*review, AIMessage("noted")])[:2] == [*review, update]


def test_a_trimmed_run_carries_no_signed_thinking(updates):
    run = [HumanMessage("alert", id="h"), *_turn(1), *_turn(2), *_turn(3)]
    assert _signed(updates.send(run)) == ["ai1", "ai2", "ai3"]

    updates.middleware.max_tokens = 60
    sent = updates.send(run)
    assert 0 < len(sent) < len(run)
    assert _signed(sent) == []
    assert _signed(run) == ["ai1", "ai2", "ai3"]    # the run's own messages are untouched


def test_a_trimmed_run_keeps_the_alert_update(updates):
    run = [HumanMessage("alert", id="h"), *_turn(1)]
    update = HumanMessage("related")
    updates.queue.append(update)
    updates.send(run)

    updates.middleware.max_tokens = 80
    run = [*run, *_turn(2), *_turn(3), *_turn(4)]
    sent = updates.send(run)
    assert update in sent
    assert run[0] not in sent
    assert sent[-1] is run[-1]
    called = {call["id"] for m in sent if isinstance(m, AIMessage) for call in m.tool_calls}
    assert {m.tool_call_id for m in sent if isinstance(m, ToolMessage)} == called


@pytest.mark.parametrize("evidence, alert, budget", [
    (300, 120, 100),    # fits alone, not beside the alert
    (300, 2000, 100),   # the alert is over the window by itself
    (2000, 60, 100),    # the evidence is over the window by itself
])
def test_an_alert_update_never_takes_the_place_of_the_evidence(updates, evidence, alert, budget):
    updates.queue.append(HumanMessage("r" * alert))
    updates.send([HumanMessage("alert", id="h")])
    updates.middleware.max_tokens = budget
    dossier = [HumanMessage("e" * evidence)]
    assert updates.send(dossier) == dossier


def test_the_reply_to_a_tool_directive_loses_its_signed_thinking_afterwards(monkeypatch):
    # Only the first request has the directive, so later ones cannot vouch for that reply.
    module = _load("middleware/force_tool", monkeypatch, _LANGCHAIN)
    middleware = module.ForceToolChoice("look", provider="anthropic")
    sent = []

    async def handler(request):
        if request.tool_choice not in (None, "auto"):
            raise RuntimeError("tool_choice: type 'tool' is not supported for this model")
        sent.append(request.messages)

    run = [HumanMessage("do it", id="h")]
    asyncio.run(middleware.awrap_model_call(_Request(run), handler))
    assert "SYSTEM DIRECTIVE" in sent[0][-1].content

    run = [*run, *_turn(1), *_turn(2)]
    asyncio.run(middleware.awrap_model_call(_Request(run), handler))
    assert _signed(sent[1]) == ["ai2"]
    assert [m.id for m in sent[1]] == [m.id for m in run]


def test_a_continued_chat_goes_out_without_signed_thinking(monkeypatch):
    from chat.backend.agent.utils.state import State

    sent = {}

    class Graph:
        async def astream_events(self, payload, **kwargs):
            sent.update(payload)
            yield {"event": "on_chain_end", "name": "LangGraph",
                   "data": {"output": {"messages": [*payload["messages"], AIMessage("done")]}}}

    segments = SimpleNamespace(knowledge_base_memory="", ephemeral_rules="")
    module = _load("agent", monkeypatch, {
        "langchain.agents": {"create_agent": lambda **kwargs: Graph()},
        "langchain_openai": {"ChatOpenAI": object},
        "chat.backend.agent.db": {"PostgreSQLClient": object},
        "chat.backend.agent.llm": {"LLMManager": object, "ModelConfig": object},
        "chat.backend.agent.providers": {"create_chat_model": lambda **k: object(), "get_registry": MagicMock()},
        "chat.backend.agent.middleware": {
            name: MagicMock() for name in ("BedrockPromptCacheMiddleware", "ContextTrimMiddleware", "_ForceToolChoice")},
        "chat.backend.agent.tools.cloud_tools": {
            "get_cloud_tools": lambda: [], "set_user_context": None,
            "set_tool_capture": None, "set_websocket_context": None},
        "chat.backend.agent.prompt.prompt_builder": {
            "build_prompt_segments": lambda *a, **k: segments,
            "assemble_system_prompt_parts": lambda s: ("system", ""),
            "register_prompt_cache_breakpoints": None},
        "services.memory.injector": {"MemoryPrefetch": None},
        "chat.backend.agent.utils.prefix_cache": {"PrefixCacheManager": MagicMock()},
    })
    monkeypatch.setenv("AGENT_RECURSION_LIMIT", "50")
    monkeypatch.setattr(module, "build_cached_system_prompt", lambda *a, **k: "system")
    monkeypatch.setattr(module, "resolve_cache_style", lambda *a, **k: None)
    agent = object.__new__(module.Agent)
    agent.ctx_len, agent.websocket_sender, agent.event_loop = 10, None, None
    agent.llm_manager = SimpleNamespace(provider_mode="direct", main_llm=SimpleNamespace(temperature=0))

    history = [HumanMessage("is the disk full?", id="h"), *_turn(1)]
    state = State(question="and now?", messages=[*history, HumanMessage("and now?")],
                  model="anthropic/claude-haiku-5.5", provider_preference=[])
    asyncio.run(agent.agentic_tool_flow(state))

    assert [type(m).__name__ for m in sent["messages"]] == ["HumanMessage", "AIMessage", "ToolMessage", "HumanMessage"]
    assert _signed(sent["messages"]) == []
    assert _signed(history) == ["ai1"]      # the saved chat keeps it
    assert "is the disk full?" in str(sent["messages"][-1].content)

    state.trigger_source = "text"           # an old text is not what they are still about
    asyncio.run(agent.agentic_tool_flow(state))
    assert "is the disk full?" not in str(sent["messages"][-1].content)
