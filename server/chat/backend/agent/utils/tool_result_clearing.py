"""Keep a long investigation's requests under the model's price step.

Some models bill a whole call at a multiple of their rate once its prompt
passes a size (Haiku 5.5: five times, past 100,000 tokens). Every model turn
re-sends the whole conversation, so an investigation that reads much ends up
paying that multiple on each of its last turns.

Just before a request would reach the step, the content of older tool results
is replaced by a note. None of the result is kept: shown its first lines, the
model checks its own earlier notes against them, doubts what it cannot see
there and reads the result again. The RCA rules already tell the
agent to write its findings down because "earlier tool results may be
cleared". A model without a price step is left alone: there, clearing costs a
rewrite of the prompt cache and saves little.

What makes this safe to do mid-run:

* Messages are never removed or reordered. Only the content of a tool result
  changes, so every tool call still has its result.
* Claude signs its thinking for the exact conversation it was written after.
  A batch changes that conversation, so the thinking written before the batch
  is sent without its signed blocks: with them, the request can be refused
  ("bound to a different conversation"), which would end the investigation at
  its first batch. Thinking written after the latest batch is sent as it was
  written.
* Only results the model has already answered are cleared. A result that
  arrived after its last message has not been read yet.
* It happens in batches. A result, once cleared, stays cleared in the same
  way on every later turn, so the provider's prompt cache is rewritten once
  per batch and read on the turns in between. Writing the cache costs more
  than reading it at the higher rate, so a batch that would not leave room
  for more turns under the step is not made.
* The most recent results, short results, and guidance the agent asked for
  (a skill, a memory entry) are kept.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Set, Tuple

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from .message_content import extract_text_from_content, without_signed_thinking

logger = logging.getLogger(__name__)

# How close to the step a request may come. Its size is the last call's own
# count plus what was added since, sized as dense text, so the margin only has
# to cover text denser than that. Clearing sooner clears in runs that would
# have ended under the step anyway.
STEP_MARGIN = 0.96
# A batch rewrites the prompt cache from the first result it changes, so it has
# to be worth that: it clears at least MIN_BATCH_SHARE of the step, in tokens,
# and brings the request down to CLEAR_DOWN_TO of it, leaving room for several
# more turns. Without that a conversation sitting at the step clears one more
# result on every turn and never reads its cache.
MIN_BATCH_SHARE = 0.1
CLEAR_DOWN_TO = 0.8
# The newest tool results are what the agent is reasoning about right now.
KEEP_RECENT_RESULTS = 6
# When clearing everything older than those is not enough, how few may be kept.
KEEP_RECENT_AT_LEAST = 2
# Clearing a short result saves nothing worth the lost evidence.
MIN_CLEARED_CHARS = 800
# Results that are instructions or knowledge the agent fetched on purpose. A
# cleared skill could not be loaded again: load_skill answers "already loaded".
KEPT_TOOLS = frozenset({"load_skill", "read_memory"})
# Characters per token of a tool output, at the low end of what command output,
# logs and JSON measure (1.65 to 2.5, median 1.9; prose is near 4). Used where
# guessing a size too small costs the higher rate.
DENSE_CHARS_PER_TOKEN = 1.6


def _tokens(message: Any) -> int:
    """An estimate of a message's size that does not come out low for a tool result."""
    estimate = count_tokens_approximately([message])
    if isinstance(message, ToolMessage):
        estimate = max(estimate, int(len(extract_text_from_content(message.content)) / DENSE_CHARS_PER_TOKEN))
    return estimate


def _key(message: Any) -> Any:
    """What identifies a message from one turn to the next."""
    if isinstance(message, ToolMessage) and getattr(message, "tool_call_id", None):
        return ("tool", message.tool_call_id)
    if getattr(message, "id", None):
        return ("id", message.id)
    return ("obj", id(message))


def stub_for(message: ToolMessage) -> str:
    """What a cleared result is replaced by."""
    name = getattr(message, "name", None) or "a tool"
    size = len(extract_text_from_content(message.content))
    return (
        f"[This result of {name} ({size:,} characters) was cleared to keep the conversation small, after "
        "you had read all of it. What you wrote about it afterwards was based on the full result and still "
        "stands. Run the call again if you need to see it.]"
    )


class ToolResultClearing:
    """Per-run record of which tool results are cleared."""

    def __init__(
        self,
        price_step_tokens: int,
        keep_recent: int = KEEP_RECENT_RESULTS,
        min_chars: int = MIN_CLEARED_CHARS,
    ):
        self.clear_at_tokens = int(price_step_tokens * STEP_MARGIN)
        self.min_batch_tokens = int(price_step_tokens * MIN_BATCH_SHARE)
        self.clear_down_to_tokens = int(price_step_tokens * CLEAR_DOWN_TO)
        self.keep_recent = keep_recent
        self.min_chars = min_chars
        self._cleared: Set[Any] = set()
        # The assistant messages written before the latest batch, and what it saved:
        # the size they report is that of a request from before it.
        self._before_batch: Set[Any] = set()
        self._saved_tokens = 0
        self.batches = 0
        self._said_too_large = False

    def _rendered(self, messages: List[Any]) -> List[Any]:
        """``messages`` with every result cleared so far replaced by its note.

        The assistant messages from before the latest batch lose their signed
        thinking: it was signed for the results as they were.
        """
        if not self._cleared:
            return list(messages)
        return [self._as_sent(m) for m in messages]

    def _as_sent(self, message: Any) -> Any:
        if isinstance(message, ToolMessage) and _key(message) in self._cleared:
            return message.model_copy(update={"content": stub_for(message)})
        if isinstance(message, AIMessage) and _key(message) in self._before_batch:
            unsigned = without_signed_thinking(message.content)
            if unsigned != message.content:
                return message.model_copy(update={"content": unsigned})
        return message

    def request_tokens(self, messages: List[Any]) -> Optional[int]:
        """The size of the request these messages make, system prompt and tools included.

        The provider counted the last request; what came after it is estimated.
        None before the first answer, or when the provider reports no count:
        then nothing is cleared.
        """
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            usage = getattr(message, "usage_metadata", None) if isinstance(message, AIMessage) else None
            if usage and usage.get("input_tokens"):
                counted = int(usage["input_tokens"]) + int(usage.get("output_tokens") or 0)
                if _key(message) in self._before_batch:
                    counted -= self._saved_tokens
                return counted + sum(_tokens(m) for m in messages[index + 1:])
        return None

    def _clearable(self, messages: List[Any], keep: int) -> List[int]:
        """Indexes of results a new batch may clear, oldest first, with the ``keep`` newest left.

        A result after the last assistant message has not been read yet, and is
        never one of them.
        """
        read_until = max((i for i, m in enumerate(messages) if isinstance(m, AIMessage)), default=-1)
        results = [i for i, m in enumerate(messages) if isinstance(m, ToolMessage)]
        older = results[:-keep] if keep else results
        return [
            i for i in older
            if i < read_until
            and _key(messages[i]) not in self._cleared
            and (getattr(messages[i], "name", None) or "") not in KEPT_TOOLS
            and len(extract_text_from_content(messages[i].content)) >= self.min_chars
        ]

    def _batch(self, messages: List[Any], size: int) -> Tuple[List[int], int]:
        """The results to clear now and the tokens that saves; nothing when it is not worth a cache rewrite."""
        for keep in range(self.keep_recent, min(self.keep_recent, KEEP_RECENT_AT_LEAST) - 1, -1):
            batch = self._clearable(messages, keep)
            saved = sum(
                _tokens(messages[i]) - _tokens(messages[i].model_copy(update={"content": stub_for(messages[i])}))
                for i in batch
            )
            if saved >= self.min_batch_tokens and size - saved <= self.clear_down_to_tokens:
                return batch, saved
        return [], 0

    def apply(self, messages: List[Any]) -> List[Any]:
        """The conversation to send this turn. The input list and its messages are not changed."""
        size = self.request_tokens(messages)
        if size is None or size < self.clear_at_tokens:
            return self._rendered(messages)
        batch, saved = self._batch(messages, size)
        if not batch:
            if not self._said_too_large:
                self._said_too_large = True
                logger.info(
                    "[ToolResultClearing] request of ~%d tokens is at the price step and no batch of older "
                    "results would bring it down to %d: nothing cleared", size, self.clear_down_to_tokens,
                )
            return self._rendered(messages)
        self._cleared.update(_key(messages[i]) for i in batch)
        self.batches += 1
        self._before_batch = {_key(m) for m in messages if isinstance(m, AIMessage)}
        self._saved_tokens = saved
        logger.info(
            "[ToolResultClearing] batch %d: request of ~%d tokens, cleared %d tool results (~%d tokens)",
            self.batches, size, len(batch), saved,
        )
        return self._rendered(messages)


def clearing_for_run(state: Any, model_name: str, *, routed: bool) -> Optional[ToolResultClearing]:
    """A clearer for this run, or None.

    None when the switch is off, the run is not an alert investigation, or its
    model has no price step. A routed run hands a conversation from one model
    to another and sizes each to its own window; it is left alone.
    """
    if routed:
        return None
    from chat.backend.agent.rca_switches import UNDER_PRICE_STEP, investigation_switch
    from .cache_control import price_step

    step = price_step(model_name)
    if step is None or not investigation_switch(UNDER_PRICE_STEP, state):
        return None
    return ToolResultClearing(step[0])
