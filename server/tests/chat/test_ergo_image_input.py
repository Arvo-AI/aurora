"""Image turns must not reach Ergo or silently switch the user's chosen provider."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import HumanMessage

from chat.backend.agent.ergo import (
    ERGO_GLOBAL_PROFILE, ERGO_OPENROUTER_ID, ERGO_US_PROFILE, ErgoImageInputError,
)
from chat.backend.agent.llm import LLMManager, ModelConfig


@pytest.fixture
def messages():
    # A text follow-up still sends the image from the earlier turn.
    return [HumanMessage(content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]),
            HumanMessage(content="Tell me more")]


@pytest.fixture
def manager():
    instance = LLMManager.__new__(LLMManager)
    instance.main_llm = Mock(model_name=ERGO_OPENROUTER_ID)
    instance.vision_llm = Mock(model_name="custom/vision")
    instance._get_or_create_model = Mock()
    return instance


@pytest.mark.parametrize("selected", [ERGO_OPENROUTER_ID, f"bedrock/{ERGO_US_PROFILE}", f"bedrock/{ERGO_GLOBAL_PROFILE}"])
def test_direct_invoke_rejects_image_without_switching_providers(manager, messages, selected):
    with pytest.raises(ErgoImageInputError, match="Select a vision-capable model"):
        manager.invoke(messages, selected_model=selected)
    manager._get_or_create_model.assert_not_called()
    manager.vision_llm.invoke.assert_not_called()


@pytest.mark.parametrize("profile", [ERGO_US_PROFILE, ERGO_GLOBAL_PROFILE])
def test_text_only_vision_default_rejected_by_its_native_id(manager, messages, profile):
    manager.vision_llm.model_name = profile
    with pytest.raises(ErgoImageInputError):
        manager.invoke(messages)
    manager.vision_llm.invoke.assert_not_called()


@pytest.mark.parametrize("prompt", [
    [{"role": "user", "content": [{"type": "input_image", "image_url": "image.png"}]}],
    [("human", [{"type": "image", "url": "image.png"}])],
])
def test_image_check_accepts_langchain_message_formats(manager, prompt):
    with pytest.raises(ErgoImageInputError):
        manager.invoke(prompt, selected_model=ERGO_OPENROUTER_ID)
    manager._get_or_create_model.assert_not_called()


def test_existing_vision_and_text_routes_are_unchanged(manager, messages):
    manager.invoke(messages)
    manager.vision_llm.invoke.assert_called_once_with(messages)
    manager.invoke(messages, selected_model="custom/vision")
    manager._get_or_create_model.assert_called_once_with("custom/vision")
    manager.invoke("text only", selected_model=ERGO_OPENROUTER_ID)
    manager._get_or_create_model.assert_called_with(ERGO_OPENROUTER_ID)
    manager._get_or_create_model.return_value.invoke.assert_called_with("text only")


@pytest.fixture
def agent_module():
    # Load an isolated copy: CI does not install the production tool/prompt stack,
    # and these collaborators should not run at all for a rejected image turn.
    module_path = Path(__file__).resolve().parents[2] / "chat/backend/agent/agent.py"
    spec = importlib.util.spec_from_file_location("chat.backend.agent._ergo_test", module_path)
    module = importlib.util.module_from_spec(spec)
    unused_modules = ("chat.backend.agent.tools.cloud_tools", "chat.backend.agent.utils.prefix_cache",
                      "chat.backend.agent.prompt.prompt_builder", "services.memory.injector")
    with patch.dict(sys.modules, {name: Mock() for name in unused_modules}):
        spec.loader.exec_module(module)

    return module


def test_agent_rejects_the_image_before_enrichment_or_model_calls(agent_module, messages, monkeypatch):
    agent = Mock(spec=agent_module.Agent)
    agent.ctx_len = 1  # The previous image is exactly at the retained history boundary.
    monkeypatch.setattr(ModelConfig, "VISION_MODEL", ERGO_OPENROUTER_ID)
    for selected in (ERGO_OPENROUTER_ID, f"bedrock/{ERGO_US_PROFILE}", f"bedrock/{ERGO_GLOBAL_PROFILE}", None):
        state = SimpleNamespace(messages=messages, model=selected)
        turn = agent_module.Agent.agentic_tool_flow(agent, state)
        with pytest.raises(ErgoImageInputError, match="text only"):
            asyncio.run(turn)
    agent._fetch_session_files.assert_not_called()


def test_older_image_does_not_reject_a_text_only_window(agent_module, messages):
    agent = Mock(spec=agent_module.Agent)
    agent.ctx_len = 1
    # Stop immediately after validation, before tools or a model can be initialized.
    agent._log_attachments.side_effect = StopAfterValidation
    state = SimpleNamespace(messages=[*messages, HumanMessage(content="New question")], model=ERGO_OPENROUTER_ID)
    turn = agent_module.Agent.agentic_tool_flow(agent, state)
    with pytest.raises(StopAfterValidation):
        asyncio.run(turn)
    agent._log_attachments.assert_called_once_with(state)


class StopAfterValidation(Exception):
    pass
