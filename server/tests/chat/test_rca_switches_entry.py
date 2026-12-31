"""The switches, through the code that starts a run: what the model is given with each on and off."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from chat.background.rca_prompt_builder import build_rca_prompt

from chat.backend.agent.rca_switches import GRAPH_CONTEXT, TRIMS
from tests.chat.test_signed_thinking_prefix import _load

RCA_CONTEXT = {"source": "grafana", "user_id": "u1", "trigger_metadata": {"source": "grafana"}}


def _bound_tools(monkeypatch, extra_tools=(), logged=None, **state_fields):
    """Names of the tools ``agentic_tool_flow`` hands the model for one run."""
    from chat.backend.agent.utils.state import State

    bound = {}

    class Graph:
        async def astream_events(self, payload, **kwargs):
            yield {"event": "on_chain_end", "name": "LangGraph",
                   "data": {"output": {"messages": [*payload["messages"], AIMessage("done")]}}}

    def create_agent(**kwargs):
        bound["tools"] = [tool.name for tool in kwargs["tools"]]
        return Graph()

    tools = [SimpleNamespace(name=name) for name in ("on_prem_kubectl", "get_mttr", "cloud_exec", *extra_tools)]
    segments = SimpleNamespace(knowledge_base_memory="", ephemeral_rules="", is_rca_background=logged is not None)
    if logged is not None:
        from chat.backend.agent.prompt import breakdown
        monkeypatch.setattr(breakdown, "log_prompt_breakdown",
                            lambda _segments, sent, **_k: logged.extend(tool.name for tool in sent))
    module = _load("agent", monkeypatch, {
        "langchain.agents": {"create_agent": create_agent},
        "langchain_openai": {"ChatOpenAI": object},
        "chat.backend.agent.db": {"PostgreSQLClient": object},
        "chat.backend.agent.llm": {"LLMManager": object, "ModelConfig": object},
        "chat.backend.agent.providers": {"create_chat_model": lambda **k: object(), "get_registry": MagicMock()},
        "chat.backend.agent.middleware": {
            name: MagicMock() for name in ("BedrockPromptCacheMiddleware", "ContextTrimMiddleware", "_ForceToolChoice")},
        "chat.backend.agent.tools.cloud_tools": {
            "get_cloud_tools": lambda: list(tools), "set_user_context": None,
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
    state = State(question="alert", messages=[HumanMessage("alert")], model="anthropic/claude-haiku-5.5",
                  provider_preference=[], **state_fields)
    asyncio.run(agent.agentic_tool_flow(state))
    return bound["tools"]


INVESTIGATION = dict(is_background=True, incident_id="inc-1", rca_context=RCA_CONTEXT)


def test_an_investigation_is_bound_without_the_reporting_tools_only_under_the_switch(monkeypatch):
    monkeypatch.delenv(TRIMS, raising=False)
    assert _bound_tools(monkeypatch, **INVESTIGATION) == ["on_prem_kubectl", "get_mttr", "cloud_exec"]
    monkeypatch.setenv(TRIMS, "true")
    assert _bound_tools(monkeypatch, **INVESTIGATION) == ["cloud_exec", "on_prem_kubectl"]
    # A chat keeps every tool
    assert _bound_tools(monkeypatch) == ["on_prem_kubectl", "get_mttr", "cloud_exec"]


def test_the_prompt_sizes_logged_are_of_the_tools_actually_sent(monkeypatch):
    logged = []
    sent = _bound_tools(monkeypatch, extra_tools=["analyze_zip_file"], logged=logged, **INVESTIGATION)
    assert "analyze_zip_file" not in sent           # no archive is mentioned, so the tool is left out
    assert logged == sent
    # A chat's prompt is not measured
    logged.clear()
    _bound_tools(monkeypatch)
    assert logged == []


@pytest.fixture
def prompt_memory(monkeypatch):
    """``memory(state)``: what the real prompt builder puts where the memory index goes."""
    from chat.backend.agent.prompt import composer
    from services.graph import rca_context

    asked = []

    def build_graph_context(user_id, first_message, *, session_id, current_incident_id):
        asked.append((user_id, first_message, session_id, current_incident_id))
        return "PACK"

    monkeypatch.setattr(rca_context, "build_graph_context", build_graph_context)
    monkeypatch.setattr(composer, "build_memory_index", lambda _user: "INDEX")

    def memory(state):
        return composer.build_prompt_segments([], "ask", False, state=state).knowledge_base_memory

    memory.asked = asked
    memory.replace = lambda answer: monkeypatch.setattr(rca_context, "build_graph_context", answer)
    return memory


# As build_rca_prompt writes an alert; any other message says nothing about what the alert is on
ALERT = build_rca_prompt("grafana", "5xx on checkout-api", {})[0]


def _state(source="grafana", messages=None):
    return SimpleNamespace(is_background=True, incident_id="inc-1", session_id="s", user_id="u1",
                           messages=messages or [SimpleNamespace(type="human", content=ALERT)],
                           rca_context={**RCA_CONTEXT, "source": source})


def test_the_pack_takes_the_place_of_the_memory_index_only_under_the_switch(monkeypatch, prompt_memory):
    monkeypatch.delenv(GRAPH_CONTEXT, raising=False)
    assert prompt_memory(_state()) == "INDEX"
    assert prompt_memory.asked == []                    # off: the service map is never asked
    monkeypatch.setenv(GRAPH_CONTEXT, "true")
    assert prompt_memory(_state()) == "PACK"
    assert prompt_memory.asked == [("u1", ALERT, "s", "inc-1")]   # with the run's chat
    # A question from Slack keeps the memory index
    assert prompt_memory(_state("slack")) == "INDEX"


def test_the_pack_is_built_from_the_message_that_carries_the_alert(monkeypatch, prompt_memory):
    monkeypatch.setenv(GRAPH_CONTEXT, "true")
    # A queued alert's run opens with a summary; the alert comes after it. A tool's copy of it is not it.
    summary = SimpleNamespace(type="human", content="## Grafana Alert\ncheckout-api was restarted")
    echoed = SimpleNamespace(type="tool", content=ALERT.replace("checkout-api", "grafana"))
    blocks = {"type": "human", "content": [{"type": "text", "text": ALERT}]}
    assert prompt_memory(_state(messages=[summary, echoed, blocks])) == "PACK"
    assert prompt_memory.asked == [("u1", ALERT, "s", "inc-1")]
    # No alert among the messages (a continued run holds what the earlier one left): the index stays
    prompt_memory.asked.clear()
    assert prompt_memory(_state(messages=[summary, echoed])) == "INDEX"
    assert prompt_memory.asked == []


def test_the_pack_is_built_with_the_access_the_run_is_pinned_to(monkeypatch, prompt_memory):
    from utils.auth import connector_access

    monkeypatch.setenv(GRAPH_CONTEXT, "true")
    pinned = connector_access.Access(grants=[], roles=["viewer"])
    prompt_memory.replace(lambda user_id, *_a, **_k: "PACK" if connector_access.access_for(user_id) is pinned else "")
    token = connector_access.push_connector_access(pinned)
    try:
        assert prompt_memory(_state()) == "PACK"
    finally:
        connector_access.pop_connector_access(token)


def test_no_pack_or_a_failure_leaves_the_memory_index(monkeypatch, prompt_memory):
    monkeypatch.setenv(GRAPH_CONTEXT, "true")
    prompt_memory.replace(lambda *a, **k: None)
    assert prompt_memory(_state()) == "INDEX"
    prompt_memory.replace(lambda *a, **k: 1 / 0)
    assert prompt_memory(_state()) == "INDEX"
