"""The router, driven through a real LangChain agent graph.

Each test scripts what the cheap and the strong model answer and checks who
served which step and what the strong model was shown.
"""

from __future__ import annotations

import asyncio

import pytest

# CI stubs langchain; these tests need the real agent graph.
pytest.importorskip("langchain.agents.factory")

from langchain.agents import create_agent  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool

from chat.backend.agent.routing.config import RoutingSettings
from chat.backend.agent.routing.middleware import ModelRoutingMiddleware
from chat.backend.agent.routing.plan import Plan, PlanMode

from .fakes import call, say, scripted

ALERT = "KubePodCrashLooping: worker in namespace shop"


@tool
def kubectl(command: str) -> str:
    """Run a read-only kubectl command."""
    if "logs" in command:
        return "OOMKilled: container worker exceeded memory limit 64Mi"
    if "broken" in command:
        return "Error: connection refused"
    if "dump" in command:
        return "x" * 66_000
    return f"output of {command}"


def run(plan, cheap, strong, settings=None, reviewer=None):
    middleware = ModelRoutingMiddleware(
        plan,
        settings or RoutingSettings(enabled=True),
        models={"gather": cheap, "conclude": strong, **({"review": reviewer} if reviewer else {})},
        system_prompts={"gather": "SYSTEM gather", "conclude": SystemMessage(content="SYSTEM conclude")},
    )
    graph = create_agent(model=strong, tools=[kubectl], system_prompt="SYSTEM conclude", middleware=[middleware])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=ALERT)]}, config={"recursion_limit": 60}))
    return result["messages"], middleware.trace


def plan(mode=PlanMode.GATHER_THEN_CONCLUDE, audit=False):
    return Plan(mode=mode, strong_model="strong", cheap_model="cheap", audit=audit)


def text_of(messages):
    out = []
    for m in messages:
        blocks = m.content if isinstance(m.content, list) else [{"text": m.content}]
        out.extend(str(b.get("text", "")) for b in blocks)
    return "\n".join(out)


def test_cheap_gathers_and_strong_concludes_from_the_evidence():
    cheap = scripted("cheap", [
        call("kubectl", "c1", command="get pods -n shop"),
        call("kubectl", "c2", command="logs worker -n shop --previous"),
        say("Draft: worker is OOMKilled, limit 64Mi."),
    ])
    strong = scripted("strong", [say("Root cause: the worker's 64Mi memory limit is too low.")])

    messages, trace = run(plan(), cheap, strong)

    assert len(cheap.requests) == 3
    assert len(strong.requests) == 1
    assert messages[-1].content == "Root cause: the worker's 64Mi memory limit is too low."
    # The draft is the cheap model's hand-off, not part of the transcript.
    assert not any(isinstance(m, AIMessage) and "Draft:" in str(m.content) for m in messages)

    shown = strong.requests[0]
    assert isinstance(shown[0], SystemMessage)
    assert shown[0].content == "SYSTEM conclude"
    body = text_of(shown[1:])
    assert ALERT in body
    assert "logs worker -n shop --previous" in body
    assert "OOMKilled: container worker exceeded memory limit 64Mi" in body
    assert "Draft: worker is OOMKilled, limit 64Mi." in body
    # One user message: no raw tool-call or tool-result messages from the
    # other model are replayed, and nothing for a provider to merge.
    assert [type(m) for m in shown] == [SystemMessage, HumanMessage]
    assert (trace.gather_steps, trace.handoff_reason, trace.concluded_by) == (3, "gather_complete", "strong")


def test_cheap_model_sees_its_own_system_prompt():
    cheap = scripted("cheap", [say("Draft: nothing wrong.")])
    strong = scripted("strong", [say("Final.")])
    run(plan(), cheap, strong)
    assert cheap.requests[0][0].content == "SYSTEM gather"


def test_strong_model_can_keep_investigating_and_its_prefix_stays_identical():
    cheap = scripted("cheap", [
        call("kubectl", "c1", command="get pods -n shop"),
        say("Draft: probably OOM."),
    ])
    strong = scripted("strong", [
        call("kubectl", "s1", command="logs worker -n shop --previous"),
        call("kubectl", "s2", command="get deploy worker -o yaml"),
        say("Root cause: memory limit."),
    ])

    messages, trace = run(plan(), cheap, strong)

    assert len(cheap.requests) == 2
    assert len(strong.requests) == 3
    assert trace.strong_tool_calls == 2
    assert messages[-1].content == "Root cause: memory limit."
    first, second, third = strong.requests
    # Every later strong call starts with exactly what the first one saw, so
    # the provider's prompt cache keeps hitting.
    assert second[: len(first)] == first
    assert third[: len(second)] == second
    # Its own tool calls come back to it as real tool messages.
    assert isinstance(second[-1], ToolMessage)
    assert "OOMKilled" in second[-1].content


def test_repeating_the_same_call_hands_over_without_a_draft():
    same = dict(command="get pods -n shop")
    cheap = scripted("cheap", [call("kubectl", f"c{i}", **same) for i in range(3)])
    strong = scripted("strong", [say("Final after loop.")])

    messages, trace = run(plan(), cheap, strong)

    assert len(cheap.requests) == 3
    assert len(strong.requests) == 1
    assert trace.handoff_reason == "repeated_tool_call"
    assert "did not reach a conclusion" in text_of(strong.requests[0])
    assert messages[-1].content == "Final after loop."


def test_a_streak_of_failing_tools_hands_over():
    cheap = scripted("cheap", [call("kubectl", f"c{i}", command=f"broken {i}") for i in range(4)])
    strong = scripted("strong", [say("Final.")])
    _, trace = run(plan(), cheap, strong)
    assert trace.handoff_reason == "tool_error_streak"
    assert len(cheap.requests) == 4


def test_cheap_model_failure_finishes_on_the_strong_model():
    cheap = scripted("cheap", [
        call("kubectl", "c1", command="get pods -n shop"),
        RuntimeError("ThrottlingException"),
    ])
    strong = scripted("strong", [say("Final despite the outage.")])

    messages, trace = run(plan(), cheap, strong)

    assert trace.handoff_reason == "cheap_model_error"
    assert "output of get pods -n shop" in text_of(strong.requests[0])
    assert messages[-1].content == "Final despite the outage."


def test_step_budget_hands_over():
    cheap = scripted("cheap", [call("kubectl", f"c{i}", command=f"get pods {i}") for i in range(2)])
    strong = scripted("strong", [say("Final.")])
    _, trace = run(plan(), cheap, strong, RoutingSettings(enabled=True, max_gather_steps=2))
    assert trace.handoff_reason == "gather_step_budget"
    assert len(cheap.requests) == 2


def test_prompt_budget_hands_over_before_the_expensive_tier():
    cheap = scripted("cheap", [call("kubectl", "c1", command="get pods")], prompt_tokens=95_000)
    strong = scripted("strong", [say("Final.")])
    _, trace = run(plan(), cheap, strong, RoutingSettings(enabled=True, max_gather_prompt_tokens=90_000))
    assert trace.handoff_reason == "gather_prompt_budget"
    assert len(cheap.requests) == 1


def test_prompt_budget_counts_tool_output_the_cheap_model_has_not_seen_yet():
    # Reported on the PR: an 82K prompt plus a 22K tool result went to the
    # cheap model as one 104K call with the limit at 90K.
    cheap = scripted("cheap", [call("kubectl", "c1", command="dump everything")], prompt_tokens=82_000)
    strong = scripted("strong", [say("Final.")])
    _, trace = run(plan(), cheap, strong, RoutingSettings(enabled=True, max_gather_prompt_tokens=90_000))
    assert trace.handoff_reason == "gather_prompt_budget"
    assert len(cheap.requests) == 1


def test_retried_attempt_gathers_again_and_the_strong_model_keeps_its_own_tool_results():
    cheap = scripted("cheap", [
        call("kubectl", "c1", command="get pods -n shop"),
        say("Draft one."),
        call("kubectl", "c2", command="get pods -n shop"),
        say("Draft two."),
    ])
    strong = scripted("strong", [
        RuntimeError("ReadError: peer closed connection"),
        call("kubectl", "s1", command="logs worker -n shop --previous"),
        say("Root cause: memory limit."),
    ])
    middleware = ModelRoutingMiddleware(
        plan(),
        RoutingSettings(enabled=True),
        models={"gather": cheap, "conclude": strong},
        system_prompts={"gather": "SYSTEM gather", "conclude": "SYSTEM conclude"},
    )
    graph = create_agent(model=strong, tools=[kubectl], system_prompt="SYSTEM conclude", middleware=[middleware])
    start = {"messages": [HumanMessage(content=ALERT)]}

    first_attempt = graph.ainvoke(start, config={"recursion_limit": 60})
    with pytest.raises(RuntimeError):
        asyncio.run(first_attempt)
    middleware.restart()
    result = asyncio.run(graph.ainvoke(start, config={"recursion_limit": 60}))

    assert result["messages"][-1].content == "Root cause: memory limit."
    assert len(cheap.requests) == 4
    last = strong.requests[-1]
    assert "Draft two." in text_of(last[:2])
    assert isinstance(last[-1], ToolMessage)
    assert "OOMKilled" in last[-1].content
    assert (middleware.trace.gather_steps, middleware.trace.strong_tool_calls) == (2, 1)


def test_cheap_solo_never_calls_the_strong_model():
    cheap = scripted("cheap", [
        call("kubectl", "c1", command="logs worker"),
        say("Root cause: OOM. Full report."),
    ])
    strong = scripted("strong", [])
    messages, trace = run(plan(PlanMode.CHEAP_SOLO), cheap, strong)
    assert strong.requests == []
    assert messages[-1].content == "Root cause: OOM. Full report."
    assert trace.concluded_by == "cheap"


def test_audited_solo_run_is_reviewed_by_the_strong_model():
    cheap = scripted("cheap", [say("Root cause: OOM. Full report.")])
    strong = scripted("strong", [say("Reviewed: OOM confirmed.")])
    messages, trace = run(plan(PlanMode.CHEAP_SOLO, audit=True), cheap, strong)
    assert messages[-1].content == "Reviewed: OOM confirmed."
    assert trace.draft == "Root cause: OOM. Full report."
    assert trace.concluded_by == "strong"


def test_stuck_solo_run_is_rescued_by_the_strong_model():
    cheap = scripted("cheap", [call("kubectl", f"c{i}", command="get pods") for i in range(3)])
    strong = scripted("strong", [say("Rescued.")])
    messages, trace = run(plan(PlanMode.CHEAP_SOLO), cheap, strong)
    assert messages[-1].content == "Rescued."
    assert trace.handoff_reason == "repeated_tool_call"


def test_strong_only_plan_changes_nothing():
    cheap = scripted("cheap", [])
    strong = scripted("strong", [call("kubectl", "s1", command="get pods"), say("Final.")])
    messages, _ = run(Plan(mode=PlanMode.STRONG_ONLY, strong_model="strong"), cheap, strong)
    assert cheap.requests == []
    assert [type(m) for m in strong.requests[1]] == [SystemMessage, HumanMessage, AIMessage, ToolMessage]
    assert messages[-1].content == "Final."


def _run_with_trim(monkeypatch, trim_for):
    from chat.backend.agent.utils.chat_context_manager import ChatContextManager

    monkeypatch.setitem(ChatContextManager.MODEL_CONTEXT_LIMITS, "cheap", 4_000)
    monkeypatch.setitem(ChatContextManager.MODEL_CONTEXT_LIMITS, "strong", 400_000)
    # The cheap model gathers 66K characters of evidence, more than its own window.
    cheap = scripted("cheap", [call("kubectl", "c1", command="dump everything"), say("Draft: OOM.")])
    strong = scripted("strong", [call("kubectl", "s1", command="logs worker"), say("Root cause: memory limit.")])
    routing = ModelRoutingMiddleware(
        plan(),
        RoutingSettings(enabled=True),
        models={"gather": cheap, "conclude": strong},
        system_prompts={"gather": "SYSTEM gather", "conclude": "SYSTEM conclude"},
    )
    graph = create_agent(
        model=strong, tools=[kubectl], system_prompt="SYSTEM conclude", middleware=[routing, trim_for(cheap)]
    )
    asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=ALERT)]}, config={"recursion_limit": 60}))
    return strong.requests[-1]


def test_long_strong_phase_keeps_the_handoff_when_the_cheap_window_is_smaller(monkeypatch):
    # Reported on the PR: with every call trimmed to the cheap model's window,
    # the oldest message of the strong phase, the hand-off with the alert and
    # the evidence, was the first to go.
    from chat.backend.agent.middleware import ContextTrimMiddleware

    last = _run_with_trim(
        monkeypatch, lambda cheap: ContextTrimMiddleware(model_name="strong", per_model=[(cheap, "cheap")])
    )
    assert ALERT in text_of(last)
    assert "Draft: OOM." in text_of(last)
    assert isinstance(last[-1], ToolMessage)


GATHERED = [call("kubectl", "c1", command="logs worker"), say("DRAFT: worker is OOMKilled at its 64Mi limit")]


def test_review_signs_off_the_draft_without_tools_or_the_agent_prompt():
    cheap = scripted("cheap", list(GATHERED))
    reviewer = scripted("reviewer", [say("REPORT: worker exceeds its 64Mi memory limit")])
    strong = scripted("strong", [])     # a takeover would fail the test: no reply queued

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "REPORT: worker exceeds its 64Mi memory limit"
    assert (trace.review, trace.concluded_by, trace.strong_tool_calls) == ("accepted", "strong", 0)
    shown = reviewer.requests[0]
    assert "SYSTEM conclude" not in text_of(shown)
    assert "signing off" in text_of(shown)
    assert not any(isinstance(m, (AIMessage, ToolMessage)) for m in shown)
    assert "OOMKilled: container worker exceeded memory limit 64Mi" in text_of(shown)
    assert "DRAFT: worker is OOMKilled" in text_of(shown)


def test_review_gap_goes_back_to_the_cheap_model_and_the_second_review_signs_off():
    cheap = scripted("cheap", [
        *GATHERED,
        call("kubectl", "c2", command="get deploy worker"),
        say("DRAFT 2: limit confirmed at 64Mi in the deployment"),
    ])
    reviewer = scripted("reviewer", [
        say("NEEDS_INVESTIGATION: read the memory limit from the deployment"),
        say("REPORT: worker exceeds the 64Mi limit set in its deployment"),
    ])
    strong = scripted("strong", [])

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "REPORT: worker exceeds the 64Mi limit set in its deployment"
    assert (trace.review, trace.follow_ups, trace.strong_tool_calls) == ("accepted", 1, 0)
    # The record scores what the cheap model concluded before the reviewer helped.
    assert trace.draft == "DRAFT: worker is OOMKilled at its 64Mi limit"
    # The cheap model is told what to check, after its own draft.
    assert "read the memory limit from the deployment" in text_of(cheap.requests[2])
    assert "DRAFT: worker is OOMKilled" in text_of(cheap.requests[2])
    # The second review starts with the first one's prompt, unchanged, and adds only the new step.
    first, second = reviewer.requests
    assert second[: len(first)] == first
    assert "output of get deploy worker" in text_of(second[len(first):])
    assert "OOMKilled: container worker" not in text_of(second[len(first):])


def test_second_gap_hands_the_tools_to_the_strong_model():
    cheap = scripted("cheap", [*GATHERED, say("DRAFT 2: still the memory limit")])
    reviewer = scripted("reviewer", [
        say("NEEDS_INVESTIGATION: read the memory limit from the deployment"),
        say("NEEDS_INVESTIGATION: the limit is still not shown"),
    ])
    strong = scripted("strong", [call("kubectl", "s1", command="get deploy worker"), say("REPORT after checking")])

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "REPORT after checking"
    assert (trace.review, trace.follow_ups, trace.strong_tool_calls) == ("escalated", 1, 1)
    assert "the limit is still not shown" in text_of(strong.requests[0])
    assert not any("NEEDS_INVESTIGATION" in str(m.content) for m in messages)


@pytest.mark.parametrize(
    "metadata",
    [{"stopReason": "max_tokens"}, {"stop_reason": "max_tokens"}, {"finish_reason": "length"}],
)
def test_review_report_cut_off_at_the_output_limit_is_not_a_sign_off(metadata):
    # Reported on the PR: two of five live reviews stopped at 4,096 output
    # tokens and the half-written report was stored as the final answer.
    cheap = scripted("cheap", [call("kubectl", "c1", command="logs worker"), say("Draft: OOM.")])
    cut = AIMessage(content="The verified root cause is", response_metadata=metadata)
    reviewer = scripted("reviewer", [cut])
    strong = scripted("strong", [say("Root cause: the 64Mi memory limit. Raise it to 256Mi.")])

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "Root cause: the 64Mi memory limit. Raise it to 256Mi."
    assert trace.final == "Root cause: the 64Mi memory limit. Raise it to 256Mi."
    assert trace.review == "escalated"
    assert "cut off" in text_of(strong.requests[0])


def test_failed_review_call_falls_back_to_a_takeover():
    cheap = scripted("cheap", list(GATHERED))
    reviewer = scripted("reviewer", [RuntimeError("provider down")])
    strong = scripted("strong", [say("REPORT from takeover")])

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "REPORT from takeover"
    assert trace.review == "escalated"


def test_stuck_cheap_model_skips_the_review():
    cheap = scripted("cheap", [call("kubectl", f"c{i}", command="get pods") for i in range(3)])
    reviewer = scripted("reviewer", [])
    strong = scripted("strong", [say("REPORT")])

    _, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert trace.review == ""
    assert reviewer.requests == []


@pytest.mark.parametrize("with_review", [False, True])
def test_strong_model_outage_leaves_the_cheap_models_own_report(with_review):
    # Seen on a live run: the provider answered 503 for the strong model on the
    # review and on the takeover, and a finished investigation ended as an error.
    down = RuntimeError("ServiceUnavailableException: Bedrock is unable to process your request")
    cheap = scripted("cheap", [*GATHERED, say("FULL REPORT: worker is OOMKilled at 64Mi. Not reviewed.")])
    reviewer = scripted("reviewer", [down]) if with_review else None
    strong = scripted("strong", [down])

    messages, trace = run(plan(), cheap, strong, reviewer=reviewer)

    assert messages[-1].content == "FULL REPORT: worker is OOMKilled at 64Mi. Not reviewed."
    assert (trace.concluded_by, trace.handoff_reason) == ("cheap", "strong_model_error")
    asked = cheap.requests[-1]
    assert "not available" in text_of(asked[-1:])
    assert "DRAFT: worker is OOMKilled" in text_of(asked[-2:-1])
    assert "OOMKilled: container worker exceeded memory limit 64Mi" in text_of(asked)


def test_strong_model_failing_after_its_own_tool_calls_is_still_an_error():
    cheap = scripted("cheap", list(GATHERED))
    strong = scripted("strong", [call("kubectl", "s1", command="get deploy worker"), RuntimeError("provider down")])
    routed = plan()
    with pytest.raises(RuntimeError, match="provider down"):
        run(routed, cheap, strong)
