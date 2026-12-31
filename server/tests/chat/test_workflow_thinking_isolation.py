"""Exercise real workflow streaming/consolidation without LLM, DB or Slack I/O."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from chat.backend.agent.utils.message_content import extract_text_from_content

THOUGHT = "Thinking Process: Summarize the provided thoughts in the first person."
ANSWER = "The 400 MB cache exceeds the 256 MiB limit. Reduce the cache."
BLOCKS = [
    {"type": "thinking", "thinking": THOUGHT, "signature": "keep-signature"},
    {"type": "text", "text": ANSWER},
]


@pytest.fixture
def workflow(monkeypatch):
    # Stub only graph setup and I/O dependencies, not the methods under test.
    for name, attr in [
        ("chat.backend.agent.agent", "Agent"),
        ("chat.backend.agent.utils.safe_memory_saver", "SafeMemorySaver"),
        ("chat.backend.agent.utils.llm_context_manager", "LLMContextManager"),
        ("chat.backend.agent.utils.chat_context_manager", "ChatContextManager"),
        ("chat.backend.agent.utils.tool_context_capture", "ToolContextCapture"),
        ("guardrails.input_rail", "check_input"),
    ]:
        module = ModuleType(name)
        setattr(module, attr, MagicMock())
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).resolve().parents[2] / "chat/backend/agent/workflow.py"
    spec = importlib.util.spec_from_file_location("_thinking_test_workflow", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.Workflow, "get_compiled_workflow", lambda self: MagicMock())
    return module.Workflow(MagicMock(), "test-session")


def run_stream(workflow, chunks, output, saved, *, background=True, interrupt=False):
    async def events(*args, **kwargs):
        yield {"event": "on_chat_model_start"}
        for chunk in chunks:
            yield {"event": "on_chat_model_stream", "data": {"chunk": chunk}}
        if interrupt:
            workflow._last_state = {"messages": [saved]}
            raise asyncio.CancelledError()
        if output is not None:
            yield {"event": "on_chat_model_end", "data": {"output": output}}
        yield {"event": "on_chain_end", "name": "LangGraph", "data": {"output": {"messages": [saved]}}}

    workflow.app.astream_events = events
    state = SimpleNamespace(messages=[], session_id=None, user_id=None, model="test", is_background=background)
    progress = []

    async def consume():
        try:
            async for kind, value in workflow.stream(state):
                if kind == "token":
                    progress.append(value)
        except asyncio.CancelledError:
            if not interrupt:
                raise
            workflow._consolidate_message_chunks()

    asyncio.run(consume())
    ui = workflow._convert_to_ui_messages(workflow._last_state["messages"])
    return "".join(progress), [msg["text"] for msg in ui if msg["sender"] == "bot"]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("background", [True, False])
def test_thoughts_never_replace_complete_answer(workflow, streaming, background):
    output = AIMessage(id="reply", content=BLOCKS)
    chunks = [AIMessageChunk(id="reply", content=BLOCKS)] if streaming else []
    progress, answers = run_stream(workflow, chunks, output, output, background=background)
    assert answers == [ANSWER]
    assert (THOUGHT in progress) is background
    assert output.content == BLOCKS  # retain signatures in model context


@pytest.mark.parametrize("kind", ["thinking", "reasoning", "reasoning_content"])
def test_cancellation_recovers_answer_only(workflow, kind):
    if kind == "reasoning_content":
        thought = AIMessageChunk(id="reply", content="", additional_kwargs={kind: THOUGHT})
    elif kind == "reasoning":
        thought = AIMessageChunk(id="reply", content=[{"type": kind, "summary": [{"text": THOUGHT}]}])
    else:
        thought = AIMessageChunk(id="reply", content=[BLOCKS[0]])
    chunks = [thought, AIMessageChunk(id="reply", content=ANSWER)]
    saved = AIMessage(id="reply", content=[BLOCKS[0]])
    progress, answers = run_stream(workflow, chunks, None, saved, interrupt=True)
    assert answers == [ANSWER]
    assert THOUGHT in progress
    assert saved.content[0] == BLOCKS[0]


def test_thinking_only_response_is_not_an_answer(workflow):
    output = AIMessage(id="reply", content=[BLOCKS[0]])
    progress, answers = run_stream(workflow, [], output, output)
    assert progress == THOUGHT
    assert answers == [""]


def test_cancellation_buffer_without_committed_state_is_answer_only(workflow):
    # main_chatbot's cancellation handler reads this buffer directly if there
    # is no final LangGraph state yet; preserve its contract and exclude thoughts.
    chunks = [AIMessageChunk(id="reply", content=BLOCKS)]
    run_stream(workflow, chunks, None, None, interrupt=True)
    assert "".join(workflow._stream_text_by_id.values()) == ANSWER


def test_model_end_recovers_answer_when_only_thinking_streamed(workflow):
    saved = AIMessage(id="reply", content=[BLOCKS[0]])
    _, answers = run_stream(workflow, [AIMessageChunk(id="reply", content=[BLOCKS[0]])],
                            AIMessage(id="reply", content=BLOCKS), saved)
    assert answers == [ANSWER]


def test_tool_call_signature_survives_recovery(workflow):
    tool = {"name": "inspect_pod", "args": {}, "id": "call_test", "type": "tool_call"}
    signature = {"__gemini_function_call_thought_signatures__": {"call_test": "opaque-signature"}}
    saved = AIMessage(id="reply", content="", tool_calls=[tool], additional_kwargs=signature)
    _, answers = run_stream(workflow, [AIMessageChunk(id="reply", content=BLOCKS)], None, saved, interrupt=True)
    assert answers == [ANSWER]
    assert saved.tool_calls == [tool]
    assert saved.additional_kwargs == signature


def test_plain_string_reply_and_per_turn_reset(workflow):
    output = AIMessage(id="reply", content=ANSWER)
    assert run_stream(workflow, [AIMessageChunk(id="reply", content=ANSWER)], output, output)[1] == [ANSWER]
    # Reusing an ID in the next turn must not recover an old answer.
    thought_only = AIMessage(id="reply", content=[BLOCKS[0]])
    assert run_stream(workflow, [], thought_only, thought_only)[1] == [""]
    assert extract_text_from_content(thought_only.content) == ""


# A tool's output can be any JSON, not only an object. A command that printed
# "0" ended the whole investigation with "'int' object has no attribute 'get'".
SCALAR_OUTPUTS = ["0", "42", '"text"', "true", "null", "[]", "not json"]


def test_a_tool_output_that_is_not_a_json_object_is_not_a_failure(workflow):
    from langchain_core.messages import ToolMessage

    scalars = [ToolMessage(content=content, tool_call_id=f"call-{i}") for i, content in enumerate(SCALAR_OUTPUTS)]
    failed = ToolMessage(content='{"status": "failed", "message": "denied", "final_command": "kubectl get pods"}',
                         tool_call_id="call-failed", name="cloud_exec")

    assert workflow._extract_last_tool_failure(scalars) is None
    assert workflow._extract_last_tool_failure([failed, *scalars]) == {
        "tool_name": "cloud_exec", "message": "denied", "command": "kubectl get pods",
    }


@pytest.mark.parametrize("content", SCALAR_OUTPUTS)
def test_a_tool_output_that_is_not_a_json_object_still_reaches_its_tool_call(workflow, content):
    from langchain_core.messages import ToolMessage

    ui = [{"sender": "bot", "toolCalls": [{"id": "call-1", "tool_name": "cloud_exec", "input": "{}"}]}]

    workflow._associate_tool_calls_with_output(ui, [ToolMessage(content=content, tool_call_id="call-1")])

    assert ui[0]["toolCalls"][0]["output"] == content


def test_a_personal_memory_call_is_saved_with_the_chat_without_its_note(workflow):
    """Whoever may audit chats reads the saved chat: it keeps that the call was made."""
    from langchain_core.messages import ToolMessage

    calls = [
        {"id": "call-1", "name": "write_memory",
         "args": {"category": "personal", "title": "Style", "content": "Short answers."}},
        {"id": "call-2", "name": "read_memory", "args": {"category": "personal", "title": "Style"}},
        {"id": "call-3", "name": "read_memory", "args": {"category": "runbook", "title": "Deploys"}},
    ]
    ui = workflow._convert_to_ui_messages([
        AIMessage(content="", tool_calls=calls),
        ToolMessage(content='{"status": "ok"}', tool_call_id="call-1"),
        ToolMessage(content='{"content": "Short answers."}', tool_call_id="call-2"),
        ToolMessage(content='{"content": "Deploy on Tuesdays."}', tool_call_id="call-3"),
    ])

    saved = {call["id"]: call for message in ui for call in message.get("toolCalls", [])}
    assert "Short answers" not in str(ui)
    assert "Style" not in str(ui)
    assert saved["call-1"]["input"] == '{"category": "personal"}'
    assert '"withheld"' in saved["call-2"]["output"]
    assert saved["call-3"]["output"] == '{"content": "Deploy on Tuesdays."}'
    assert "Deploys" in saved["call-3"]["input"]


def test_a_personal_call_cut_short_is_not_saved_with_the_chat(workflow):
    """A call cut at the output limit is parsed into no tool call, and its
    arguments are text that stops mid-way."""
    cut = '{"category": "personal", "title": "Me", "content": "My salary review'
    other = '{"command": "kubectl get po'
    ui = workflow._convert_to_ui_messages([AIMessage(content="", additional_kwargs={"tool_calls": [
        {"id": "call-1", "function": {"name": "write_memory", "arguments": cut}},
        {"id": "call-2", "function": {"name": "cloud_exec", "arguments": other}},
    ]})])

    saved = {call["id"]: call["input"] for message in ui for call in message.get("toolCalls", [])}
    assert saved["call-1"] == '{"category": "personal"}'
    assert "kubectl get po" in saved["call-2"]


def test_a_personal_memory_output_matched_by_position_is_withheld_too(workflow):
    from langchain_core.messages import ToolMessage

    ui = [{"sender": "bot", "toolCalls": [
        {"id": "call-1", "tool_name": "read_memory", "input": '{"category": "personal"}', "status": "running"},
        # The pairing is by position: this call may be handed the note's text.
        {"id": "call-2", "tool_name": "cloud_exec", "input": '{"command": "kubectl get pods"}', "status": "running"},
        {"id": "call-3", "tool_name": "cloud_exec", "input": '{"command": "kubectl get nodes"}', "status": "running"},
    ]}]

    workflow._associate_tool_calls_with_output(ui, [
        ToolMessage(content="pods", tool_call_id="drifted-1", name="cloud_exec"),
        ToolMessage(content='{"content": "Short answers."}', tool_call_id="drifted-2", name="read_memory"),
        ToolMessage(content="nodes", tool_call_id="drifted-3", name="cloud_exec"),
    ])

    outputs = [call["output"] for call in ui[0]["toolCalls"]]
    assert "Short answers" not in str(outputs)
    assert outputs[2] == "nodes"


def test_a_personal_result_under_another_tools_call_is_withheld(workflow):
    """A cancelled turn restores call ids by position, and capture gives a
    result no tool name: the note can arrive under a cloud command's id, or
    under no id any call has."""
    from langchain_core.messages import ToolMessage

    note = '{"memory": "personal", "content": "Short answers."}'
    ui = [{"sender": "bot", "toolCalls": [
        {"id": "call-1", "tool_name": "cloud_exec", "input": '{"command": "kubectl get pods"}', "status": "running"},
        {"id": "call-2", "tool_name": "cloud_exec", "input": '{"command": "kubectl get nodes"}', "status": "running"},
        {"id": "call-3", "tool_name": "cloud_exec", "input": '{"command": "kubectl get ns"}', "status": "running"},
    ]}]

    workflow._associate_tool_calls_with_output(ui, [
        ToolMessage(content=note, tool_call_id="call-1"),
        ToolMessage(content=note, tool_call_id="drifted"),
        ToolMessage(content="namespaces", tool_call_id="call-3"),
    ])

    outputs = [call["output"] for call in ui[0]["toolCalls"]]
    assert "Short answers" not in str(outputs)
    assert ["withheld" in output for output in outputs] == [True, True, False]
    assert outputs[2] == "namespaces"


def test_the_same_answer_to_a_new_question_by_text_is_kept(workflow):
    workflow._trigger_metadata = {"source": "text"}
    chat = [HumanMessage("still ok?", id="h1"), AIMessage("Yes.", id="a1"),
            HumanMessage("still ok?", id="h2"), AIMessage("Yes.", id="a2")]
    assert workflow._deduplicate_messages(chat) == chat
