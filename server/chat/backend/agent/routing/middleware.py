"""Per-step model routing for one agent run.

Phases, in order, never back:

    gather    the cheap model calls tools and writes a draft
    review    the strong model reads the evidence and the draft, with no tools
              and a short prompt, and writes the report if the evidence proves
              the draft. If it finds a gap it says what to check, the cheap
              model goes and checks it, and the review reads the additions
    conclude  the strong model takes over the investigation with the tools,
              when a second review still finds a gap or the cheap model got stuck

The switch happens once. Each provider caches a prompt per model, so every
switch pays for the whole context again at the uncached rate; switching back
and forth would cost more than it saves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from .config import RoutingSettings
from .handoff import REVIEW_DIRECTIVE, build_handoff_messages, render_steps
from .plan import Plan
from .signals import cut_short, is_transport_error, message_text, stuck_reason

logger = logging.getLogger(__name__)

PHASE_GATHER = "gather"
PHASE_REVIEW = "review"
PHASE_CONCLUDE = "conclude"

NEEDS_INVESTIGATION = "NEEDS_INVESTIGATION"

# Output limit for the review call. Some providers default to 4,096 tokens,
# which a full report with commands and output can exceed.
REVIEW_MAX_TOKENS = 12_000

# The review reads about half the tokens of a takeover (no tool schemas, no
# agent prompt) and makes one call. Most of a routed run's cost is the strong
# model reading the hand-off, so this is where the saving comes from.
REVIEW_SYSTEM = (
    "You are the senior engineer signing off the root cause analysis of a production "
    "incident. Another assistant investigated with tools. You are given the alert, each "
    "of its steps with the tool output, and its draft conclusion. You have no tools in "
    "this step.\n\n"
    "Decide whether the evidence shown proves the draft's root cause.\n\n"
    "It does not if a fact the conclusion depends on is missing from the tool output, if "
    "the output contradicts it, or if another cause fits the evidence as well. In that "
    f"case reply with one line and nothing else: `{NEEDS_INVESTIGATION}: <what has to be "
    "checked, as concrete commands where you can>`. The assistant will run the checks "
    "and you will see the output.\n\n"
    "If it does, write the final report: the root cause, the evidence for it with the "
    "commands and output that show it, the impact, and the remediation with exact "
    "commands where the evidence supports them. Correct anything the draft got wrong. "
    "State only what the evidence shows. Do not mention the draft, the review or the "
    "other assistant."
)

# Added to the cheap model's system prompt when the strong model will conclude.
GATHER_ADDENDUM = (
    "\n\nYou are the evidence-gathering stage of this investigation. A second model "
    "writes the final report from what you collect. Investigate with the tools as "
    "thoroughly as you would on your own. When you have the evidence, do not write "
    "the full report. Reply with a short hand-off note and no tool call: the root "
    "cause you believe in (two or three sentences), the evidence that shows it, and "
    "anything you could not verify."
)

# The reviewer's gap, sent back to the cheap model. Once per run: the cheap
# model's cache is still warm and the review's own prompt is cached, so one
# more round costs a fraction of a takeover. A second gap means the cheap
# model is not getting there.
MAX_FOLLOW_UPS = 1

# Sent to the cheap model when the strong model cannot be reached at all. An
# unreviewed report, marked as such on the incident, is worth more to the
# person on call than a failed investigation.
STRONG_UNAVAILABLE = (
    "The model that reviews your work and writes the final report is not available right "
    "now. Write the full final report yourself, as the system prompt first described, from "
    "the evidence you gathered. This replaces the instruction to reply with a short hand-off "
    "note. Say plainly what you could not verify. No tool calls."
)
FOLLOW_UP = (
    "A reviewer read your evidence and your note and is not convinced yet:\n\n{gap}\n\n"
    "Run the checks that settle this, then reply with an updated hand-off note and no tool call."
)


@dataclass
class RoutingTrace:
    """What happened in one routed run. Written to the routing record afterwards."""

    plan: Plan
    phase: str = PHASE_GATHER
    gather_steps: int = 0
    conclude_steps: int = 0
    # Tool calls the strong model made after taking over: evidence the cheap
    # model left out.
    strong_tool_calls: int = 0
    # "accepted": the strong model signed off from the evidence.
    # "escalated": it found a gap and took over with the tools.
    review: str = ""
    # Times the review sent the cheap model back for more evidence.
    follow_ups: int = 0
    handoff_reason: str = ""
    draft: str = ""
    final: str = ""
    concluded_by: str = ""
    last_gather_prompt_tokens: int = 0
    last_gather_output_tokens: int = 0
    events: list[str] = field(default_factory=list)


def _first_ai(response: ModelResponse) -> AIMessage | None:
    for message in getattr(response, "result", None) or []:
        if isinstance(message, AIMessage):
            return message
    return None


# Tool output is dense (JSON, logs, ids): about three characters a token.
# Counting low would let a prompt through the budget, so this rounds up.
_CHARS_PER_TOKEN = 3


def _pending_tokens(messages: list[Any]) -> int:
    """Estimated size of the tool results the model has not been shown yet."""
    chars = 0
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        chars += len(message_text(message.content))
    return -(-chars // _CHARS_PER_TOKEN)


def _as_system_message(value: Any) -> SystemMessage | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, SystemMessage) else SystemMessage(content=value)


class ModelRoutingMiddleware(AgentMiddleware):
    """Run the gather phase on the cheap model and the conclusion on the strong one.

    ``models`` and ``system_prompts`` are keyed by phase. Each model carries its
    own usage callback, so every call is billed to the model that served it.
    Must sit outside the context and cache middlewares: it rewrites the message
    list, and they have to see the rewritten one.
    """

    def __init__(
        self,
        plan: Plan,
        settings: RoutingSettings,
        *,
        models: dict[str, Any],
        system_prompts: dict[str, Any],
    ):
        self.plan = plan
        self.settings = settings
        self._models = models
        self._system = {k: _as_system_message(v) for k, v in system_prompts.items()}
        self.trace = RoutingTrace(plan=plan)
        self._handoff_index: int | None = None
        self._dossier_prefix: list[Any] = []
        # After a follow-up: where the reviewer's request sits in the cheap
        # model's conversation, and the review conversation so far.
        self._follow_up_at: int | None = None
        self._follow_up_messages: list[Any] = []
        self._review_thread: list[Any] = []
        self._gap = ""
        self._latest_draft = ""

    # -- request shaping -------------------------------------------------

    def _for_phase(self, request: ModelRequest, phase: str, messages: list[Any] | None = None) -> ModelRequest:
        overrides: dict[str, Any] = {"model": self._models[phase]}
        if self._system.get(phase) is not None:
            overrides["system_message"] = self._system[phase]
        if messages is not None:
            overrides["messages"] = messages
        return request.override(**overrides)

    def _gather_messages(self, messages: list[Any]) -> list[Any] | None:
        """The cheap model's conversation, with the reviewer's request where it was made."""
        if self._follow_up_at is None:
            return None
        at = self._follow_up_at
        return [*messages[:at], *self._follow_up_messages, *messages[at:]]

    def _conclude_messages(self, messages: list[Any]) -> list[Any]:
        return [*self._dossier_prefix, *messages[self._handoff_index or 0:]]

    # -- phase logic -----------------------------------------------------

    def restart(self) -> None:
        """Start over for a retried attempt.

        A retry runs the same graph again from the original input, so the
        hand-off position and the dossier of the failed attempt describe
        messages that no longer exist. What the failed attempt cost is already
        on the usage ledger; the trace describes the attempt that finished.
        """
        events = [*self.trace.events, "restart"]
        self.trace.__dict__.update(RoutingTrace(plan=self.plan, events=events).__dict__)
        self._handoff_index = None
        self._dossier_prefix = []
        self._follow_up_at = None
        self._follow_up_messages = []
        self._review_thread = []
        self._gap = ""
        self._latest_draft = ""

    def _budget_reason(self, messages: list[Any]) -> str | None:
        if self.trace.gather_steps >= self.settings.max_gather_steps:
            return "gather_step_budget"
        # The next prompt is the last one, plus what the model answered, plus
        # the tool results that came back since.
        next_prompt = (
            self.trace.last_gather_prompt_tokens
            + self.trace.last_gather_output_tokens
            + _pending_tokens(messages)
        )
        if self.trace.gather_steps and next_prompt >= self.settings.max_gather_prompt_tokens:
            return "gather_prompt_budget"
        return None

    async def _hand_off(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        reason: str,
        draft: str | None,
    ) -> ModelResponse:
        messages = list(request.messages)
        if draft and reason == "gather_complete" and PHASE_REVIEW in self._models:
            reviewed = await self._review(request, handler, messages, draft)
            if reviewed is not None:
                return reviewed
        self._dossier_prefix = build_handoff_messages(messages, draft, reason, gap=self._gap)
        self._handoff_index = len(messages)
        self.trace.phase = PHASE_CONCLUDE
        self.trace.handoff_reason = reason
        self.trace.events.append(f"handoff:{reason}@{self.trace.gather_steps}")
        logger.info(
            "[ModelRouting] hand-off to %s after %d gather steps (%s)",
            self.plan.strong_model, self.trace.gather_steps, reason,
        )
        return await self._conclude(request, handler)

    def _review_messages(self, messages: list[Any], draft: str) -> list[Any]:
        if not self._review_thread:
            return build_handoff_messages(messages, draft, "gather_complete", directive=REVIEW_DIRECTIVE)
        # Second review: the first one's prompt is the cached prefix, and only
        # what the cheap model added since is new.
        added = render_steps(messages[self._follow_up_at or 0:]) or "(no tool calls were made)"
        return [
            *self._review_thread,
            HumanMessage(content=(
                "The assistant ran more checks.\n\n<additional_steps>\n"
                f"{added}\n</additional_steps>\n\n<draft_conclusion>\n{draft}\n</draft_conclusion>\n\n"
                f"{REVIEW_DIRECTIVE}"
            )),
        ]

    async def _review(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        messages: list[Any],
        draft: str,
    ) -> ModelResponse | None:
        """The strong model's sign-off, a follow-up gather step, or None for a takeover."""
        review_messages = self._review_messages(messages, draft)
        review_request = request.override(
            model=self._models[PHASE_REVIEW],
            system_message=SystemMessage(content=REVIEW_SYSTEM),
            messages=review_messages,
            tools=[],
            tool_choice=None,
        )
        try:
            response = await handler(review_request)
        except Exception as exc:
            logger.warning("[ModelRouting] review call failed, taking over: %s", exc)
            response = None
        ai = _first_ai(response) if response is not None else None
        text = message_text(ai.content).strip() if ai is not None else ""
        asks = NEEDS_INVESTIGATION in text[:200]
        # A report that ran into the output limit ends mid-sentence. It is not
        # a sign-off: the takeover writes the report instead.
        truncated = ai is not None and cut_short(ai)
        if text and not ai.tool_calls and not asks and not truncated:
            self.trace.review = "accepted"
            self.trace.handoff_reason = "gather_complete"
            self.trace.conclude_steps += 1
            self.trace.final = text
            self.trace.concluded_by = "strong"
            self.trace.events.append("review:accepted")
            return response

        self._gap = text.split(NEEDS_INVESTIGATION, 1)[1].lstrip(": ").strip()[:2000] if asks else ""
        if self._gap and self.trace.follow_ups < MAX_FOLLOW_UPS and not self._budget_reason(messages):
            self.trace.follow_ups += 1
            self.trace.events.append("review:follow_up")
            logger.info("[ModelRouting] review asks for more evidence: %s", self._gap[:200])
            self._review_thread = [*review_messages, AIMessage(content=text)]
            self._follow_up_at = len(messages)
            self._follow_up_messages = [
                AIMessage(content=draft), HumanMessage(content=FOLLOW_UP.format(gap=self._gap)),
            ]
            return await self._gather_step(request, handler)

        if truncated and not asks:
            self._gap = "the review's report was cut off at the output limit; write it in full"
        self._gap = self._gap or "the review did not produce a report"
        self.trace.review = "escalated"
        self.trace.events.append("review:escalated")
        logger.info("[ModelRouting] review escalated: %s", self._gap[:200])
        return None

    async def _conclude(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        try:
            response = await handler(
                self._for_phase(request, PHASE_CONCLUDE, self._conclude_messages(list(request.messages)))
            )
        except Exception as exc:
            fallback = await self._cheap_conclusion(request, handler, exc)
            if fallback is None:
                raise
            return fallback
        self.trace.conclude_steps += 1
        ai = _first_ai(response)
        if ai is not None:
            if ai.tool_calls:
                self.trace.strong_tool_calls += len(ai.tool_calls)
            else:
                self.trace.final = message_text(ai.content)
                self.trace.concluded_by = "strong"
        return response

    async def _cheap_conclusion(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        error: Exception,
    ) -> ModelResponse | None:
        """The cheap model's own report when the strong model never answered.

        Only before the strong model has done anything: once it has made tool
        calls, the conversation holds turns the cheap model cannot be shown.
        Not for a dropped connection either: the agent runs the attempt again
        and the strong model gets another chance. None means there is nothing
        to fall back to and the error stands.
        """
        if not self._latest_draft or self.trace.conclude_steps or is_transport_error(error):
            return None
        logger.warning(
            "[ModelRouting] strong model %s unavailable, %s writes the report unreviewed: %s",
            self.plan.strong_model, self.plan.cheap_model, error,
        )
        messages = list(request.messages)
        own = self._gather_messages(messages) or messages
        ask = [*own, AIMessage(content=self._latest_draft), HumanMessage(content=STRONG_UNAVAILABLE)]
        try:
            response = await handler(
                self._for_phase(request, PHASE_GATHER, ask).override(tools=[], tool_choice=None)
            )
        except Exception as exc:
            logger.warning("[ModelRouting] cheap model could not write the report either: %s", exc)
            return None
        ai = _first_ai(response)
        text = message_text(ai.content).strip() if ai is not None else ""
        if not text or ai.tool_calls:
            return None
        self.trace.gather_steps += 1
        self.trace.final = text
        self.trace.concluded_by = "cheap"
        self.trace.handoff_reason = "strong_model_error"
        self.trace.events.append("strong_unavailable:cheap_concluded")
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        if not self.plan.routed:
            return await handler(request)
        if self.trace.phase == PHASE_CONCLUDE:
            return await self._conclude(request, handler)

        reason = self._budget_reason(list(request.messages)) or stuck_reason(request.messages)
        if reason:
            return await self._hand_off(request, handler, reason, None)
        return await self._gather_step(request, handler)

    async def _gather_step(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        try:
            response = await handler(
                self._for_phase(request, PHASE_GATHER, self._gather_messages(list(request.messages)))
            )
        except Exception as exc:
            # The cheap model failed after the provider's own retries. The run
            # is worth more than the saving: finish it on the strong model.
            logger.warning("[ModelRouting] cheap model %s failed: %s", self.plan.cheap_model, exc)
            return await self._hand_off(request, handler, "cheap_model_error", None)

        self.trace.gather_steps += 1
        ai = _first_ai(response)
        usage = getattr(ai, "usage_metadata", None) or {}
        self.trace.last_gather_prompt_tokens = int(usage.get("input_tokens") or 0)
        self.trace.last_gather_output_tokens = int(usage.get("output_tokens") or 0)

        if ai is not None and ai.tool_calls:
            return response

        text = message_text(ai.content).strip() if ai is not None else ""
        if not text:
            return await self._hand_off(request, handler, "cheap_empty_answer", None)

        # The record scores the cheap model on what it concluded unaided.
        self.trace.draft = self.trace.draft or text
        self._latest_draft = text
        if not self.plan.strong_concludes:
            self.trace.final = text
            self.trace.concluded_by = "cheap"
            return response
        return await self._hand_off(request, handler, "gather_complete", text)
