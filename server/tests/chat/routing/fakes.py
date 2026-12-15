"""Scripted chat models for driving a real agent graph in routing tests."""

from __future__ import annotations

from typing import Any, List

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class ScriptedModel(BaseChatModel):
    """Returns queued replies in order and records every request it served."""

    name_: str = "scripted"
    replies: List[Any] = []
    requests: List[List[Any]] = []
    prompt_tokens: int = 1000

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.requests.append(list(messages))
        if not self.replies:
            raise AssertionError(f"{self.name_}: no reply left for call {len(self.requests)}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, AIMessage) and reply.usage_metadata is None:
            reply.usage_metadata = {
                "input_tokens": self.prompt_tokens,
                "output_tokens": 10,
                "total_tokens": self.prompt_tokens + 10,
            }
        return ChatResult(generations=[ChatGeneration(message=reply)])


def scripted(name: str, replies: list, prompt_tokens: int = 1000) -> ScriptedModel:
    return ScriptedModel(name_=name, replies=list(replies), requests=[], prompt_tokens=prompt_tokens)


def call(tool: str, call_id: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": call_id}])


def say(text: str) -> AIMessage:
    return AIMessage(content=text)
