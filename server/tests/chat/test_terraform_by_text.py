"""terraform apply, typed as a command by text: one question, with the plan in it."""
import importlib
from types import SimpleNamespace

import pytest

from utils.cloud import cloud_utils


def test_terraform_typed_as_a_command_is_asked_about_with_its_plan(monkeypatch):
    pytest.importorskip("boto3")  # the tool needs the whole server
    terminal = importlib.import_module("chat.backend.agent.tools.terminal_exec_tool")
    asked = []
    monkeypatch.setattr(terminal, "run_iac_tool", lambda **how: asked.append(how["action"]) or "asked with its plan")
    cloud_utils.set_user_context("ed", "chat", mode="confirm", state=SimpleNamespace(user_id="ed", session_id="chat", mode="confirm"))
    try:
        assert terminal.terminal_exec(command="terraform apply -auto-approve", user_id="ed", session_id="chat") == "asked with its plan"
        # Their options would be lost, or there is no plan to show: not run and not asked.
        for command in ("terraform destroy -target=aws_thing.web", "terraform -chdir=x apply -auto-approve", "cd x && terraform apply",
                        "terraform apply plan.tfplan", "tofu destroy"):
            assert "USE_IAC_TOOL" in terminal.terminal_exec(command=command, user_id="ed", session_id="chat")
    finally:
        cloud_utils.set_user_context("ed", "chat", mode="ask", state=SimpleNamespace(mode="ask"))
    assert asked == ["apply"]
