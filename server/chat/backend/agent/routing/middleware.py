"""Per-step model routing for one agent run.

Phases, in order, never back:

    gather    the cheap model calls tools
    conclude  the strong model reads the evidence and writes the answer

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
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from .config import RoutingSettings
from .handoff import build_handoff_messages
from .plan import Plan
from .signals import message_text, stuck_reason

logger = logging.getLogger(__name__)

PHASE_GATHER = "gather"
PHASE_CONCLUDE = "conclude"

# Added to the cheap model's system prompt when the strong model will conclude.
GATHER_ADDENDUM = (
    "\n\nYou are the evidence-gathering stage of this investigation. A second model "
    "writes the final report from what you collect. Investigate with the tools as "
    "thoroughly as you would on your own. When you have the evidence, do not write "
    "the full report. Reply with a short hand-off note and no tool call: the root "
    "cause you believe in (two or three sentences), the evidence that shows it, and "
    "anything you could not verify."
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

    def reset(self) -> None:
        """Start over. The agent graph was restarted after a transport error."""
        self.trace = RoutingTrace(plan=self.plan)
        self._handoff_index = None
        self._dossier_prefix = []

    # -- request shaping -------------------------------------------------

    def _for_phase(self, request: ModelRequest, phase: str, messages: list[Any] | None = None) -> ModelRequest:
        overrides: dict[str, Any] = {"model": self._models[phase]}
        if self._system.get(phase) is not None:
            overrides["system_message"] = self._system[phase]
        if messages is not None:
            overrides["messages"] = messages
        return request.override(**overrides)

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
        self._dossier_prefix = build_handoff_messages(messages, draft, reason)
        self._handoff_index = len(messages)
        self.trace.phase = PHASE_CONCLUDE
        self.trace.handoff_reason = reason
        self.trace.events.append(f"handoff:{reason}@{self.trace.gather_steps}")
        logger.info(
            "[ModelRouting] hand-off to %s after %d gather steps (%s)",
            self.plan.strong_model, self.trace.gather_steps, reason,
        )
        return await self._conclude(request, handler)

    async def _conclude(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        response = await handler(
            self._for_phase(request, PHASE_CONCLUDE, self._conclude_messages(list(request.messages)))
        )
        self.trace.conclude_steps += 1
        ai = _first_ai(response)
        if ai is not None:
            if ai.tool_calls:
                self.trace.strong_tool_calls += len(ai.tool_calls)
            else:
                self.trace.final = message_text(ai.content)
                self.trace.concluded_by = "strong"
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

        try:
            response = await handler(self._for_phase(request, PHASE_GATHER))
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

        self.trace.draft = text
        if not self.plan.strong_concludes:
            self.trace.final = text
            self.trace.concluded_by = "cheap"
            return response
        return await self._hand_off(request, handler, "gather_complete", text)
