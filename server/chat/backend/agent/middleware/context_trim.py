"""
Context safety-net middleware for LangChain create_agent.

Primary context management happens upstream — tool outputs are capped/summarized
before entering the ReAct message list (see utils/tool_output_cap.py).

This middleware provides three functions:
1. Injects correlated RCA context updates into background sessions, and keeps
   them in place for the rest of the run.
2. Clears old tool results before an alert investigation's request reaches its
   model's price step, when that is switched on (see utils/tool_result_clearing.py).
3. Safety net: if accumulated messages still exceed the model's context window
   (e.g., 200+ iterations on a 200K model), trims to the most recent messages.
"""

import logging
from typing import Awaitable, Callable, List

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import trim_messages, count_tokens_approximately

from ..utils.chat_context_manager import ChatContextManager
from ..utils.message_content import without_signed_thinking
from utils.cloud.cloud_utils import get_state_context
from chat.background.context_updates import apply_rca_context_updates
from ..utils.tool_result_clearing import clearing_for_run

logger = logging.getLogger(__name__)

# Safety net triggers at 80% of context limit — should rarely fire now that
# tool outputs are capped upstream.
_SAFETY_NET_RATIO = 0.80


class ContextSafetyMiddleware(AgentMiddleware):
    """Lightweight safety net for context overflow.

    With tool output capping in place, this should rarely trigger. It exists
    to protect small-context models (200K) during long runs (240 iterations)
    where even capped messages can accumulate past the limit.

    Args:
        model_name: Model name for context limit lookup.
        per_model: ``(model client, model name)`` pairs for calls that are
            served by another model than ``model_name``. A routed run switches
            models between steps, and each one is trimmed to its own window:
            sizing every call to the smaller model would drop the oldest
            message of a long strong-model phase, which is the hand-off that
            holds the alert and the evidence.
    """

    def __init__(self, model_name: str, per_model=()):
        self.model_name = model_name
        self.max_tokens = self._budget(model_name)
        self._per_model = {id(client): self._budget(name) for client, name in per_model}
        # (the update, the message it comes after in each conversation of this run).
        # A routed run has several: the gatherer's, the review, the conclusion.
        self._updates: List[tuple] = []
        # Decided on the first model call of the run (None: not decided yet).
        self._clearing = None
        self._clearing_decided = False
        logger.info(
            f"ContextSafetyMiddleware initialized: model={model_name}, "
            f"max_tokens={self.max_tokens}"
        )

    @staticmethod
    def _budget(model_name: str) -> int:
        return int(ChatContextManager.get_context_limit(model_name) * _SAFETY_NET_RATIO)

    def _without_old_results(self, request: ModelRequest, state) -> ModelRequest:
        """``request`` with old tool results cleared, when that is on for this run."""
        try:
            if not self._clearing_decided:
                self._clearing_decided = True
                self._clearing = clearing_for_run(state, self.model_name, routed=bool(self._per_model))
            if self._clearing is not None:
                return request.override(messages=self._clearing.apply(request.messages))
        except Exception:
            # Sending the conversation whole is always correct
            logger.warning("[ContextSafety] Tool result clearing failed; sending everything", exc_info=True)
        return request

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        # 1. Inject correlated incident updates into background RCA sessions. Each
        # one stays where it was for the rest of the run: Claude signs its thinking
        # for the exact messages before it, and refuses a request that lost one.
        if self._updates:
            request = request.override(messages=self._with_updates(request.messages))
        state = get_state_context()
        update_message = apply_rca_context_updates(state)
        if update_message:
            try:
                messages = [*request.messages, update_message]
                self._updates.append((update_message, request.messages[-1:]))
                request = request.override(messages=messages)
                logger.info(
                    f"[ContextSafety] Appended RCA context update "
                    f"(messages={len(request.messages)})"
                )
            except Exception as e:
                logger.warning(f"[ContextSafety] Failed to append context update: {e}")

        # 2. A long alert investigation stays under its model's price step (off by default).
        request = self._without_old_results(request, state)

        # 3. Safety net — trim if still over budget despite upstream capping.
        max_tokens = self._per_model.get(id(getattr(request, "model", None)), self.max_tokens)
        estimated_tokens = count_tokens_approximately(request.messages)
        if estimated_tokens <= max_tokens:
            return await handler(request)

        logger.warning(
            f"[ContextSafety] Safety net triggered: {estimated_tokens} tokens "
            f"(limit: {max_tokens}) across {len(request.messages)} messages"
        )

        # Related alerts outlive the messages around them, but not at the cost of the
        # evidence: they go when they fill half the window or leave no room for the rest.
        updates = [update for update, _ in self._updates]
        rest = [msg for msg in request.messages if not _in(msg, updates)]
        trimmed: List = []
        for kept in (updates, []):
            kept_tokens = count_tokens_approximately(kept)
            if kept_tokens > max_tokens // 2:
                continue
            trimmed = trim_messages(
                rest,
                strategy="last",
                token_counter=count_tokens_approximately,
                max_tokens=max_tokens - kept_tokens,
            )
            # Drop orphaned ToolMessages whose AIMessage (tool_use) was trimmed.
            trimmed = _drop_orphaned_tool_messages(trimmed)
            if trimmed:
                break

        if not trimmed:
            logger.warning("[ContextSafety] Trim produced empty list, keeping last 6 messages")
            trimmed = _drop_orphaned_tool_messages(rest[-6:])

        kept_ids = {id(msg) for msg in [*kept, *rest[len(rest) - len(trimmed):]]}
        trimmed = [msg for msg in request.messages if id(msg) in kept_ids]

        logger.info(
            f"[ContextSafety] Trimmed: {len(request.messages)} -> {len(trimmed)} messages, "
            f"~{estimated_tokens} -> ~{count_tokens_approximately(trimmed)} tokens"
        )

        # What is left no longer follows what Claude signed its thinking for.
        trimmed = [
            msg.model_copy(update={"content": without_signed_thinking(msg.content)})
            if isinstance(msg, AIMessage) else msg
            for msg in trimmed
        ]
        return await handler(request.override(messages=trimmed))

    def _with_updates(self, messages: List) -> List:
        """*messages* with this run's updates back in the places they were added.

        A conversation an update was not in yet gets it at the end, where nothing
        signed follows it, and keeps it there from then on.
        """
        messages = list(messages)
        for update, places in self._updates:
            at = next((i for i, msg in enumerate(messages) if _in(msg, places)), None)
            if at is None:
                at = len(messages) - 1
                places.extend(messages[-1:])
            messages.insert(at + 1, update)
        return messages


def _in(message, messages: List) -> bool:
    return any(message is m or (m.id is not None and message.id == m.id) for m in messages)


def _drop_orphaned_tool_messages(messages: List) -> List:
    """Drop ToolMessages from the front that have no matching AIMessage with tool_calls."""
    available_tool_call_ids: set = set()
    for msg in messages:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                if tc_id:
                    available_tool_call_ids.add(tc_id)

    start = 0
    for i, msg in enumerate(messages):
        if isinstance(msg, ToolMessage):
            tc_id = getattr(msg, "tool_call_id", None)
            if tc_id not in available_tool_call_ids:
                start = i + 1
                continue
        break

    if start > 0:
        logger.info(f"[ContextSafety] Dropped {start} orphaned ToolMessage(s)")

    return messages[start:]
