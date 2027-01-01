"""The run that makes automatic monitors is offered no tool that runs any program a command names."""
import importlib
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# As in test_bitbucket_file_ops.py: another conftest leaves stand-ins for these, which the real module cannot load on.
_MOCKED = ("weaviate", "celery", "celery_config", "openai", "anthropic")
_SHELLS = {"terminal_exec", "tailscale_ssh"}


@pytest.fixture
def offered(monkeypatch):
    pytest.importorskip("boto3")  # the tools need the whole server
    monkeypatch.setenv("SEARXNG_URL", "http://localhost")  # read when the module loads
    if "chat.backend.agent.tools.cloud_tools" not in sys.modules:
        for name in list(sys.modules):
            if name.split(".")[0] in _MOCKED and isinstance(sys.modules[name], MagicMock):
                monkeypatch.delitem(sys.modules, name)
    cloud_tools = importlib.import_module("chat.backend.agent.tools.cloud_tools")
    from chat.backend.agent.utils.state import State

    monkeypatch.setattr(cloud_tools, "is_tailscale_connected", lambda user: True)
    monkeypatch.setattr(cloud_tools, "_langchain_tools_cache", {})

    def names(source, background=True):
        state = State(question="q", user_id="u1", session_id="s1", is_background=background, mode="ask",
                      trigger_source=source, trigger_metadata={"source": source} if source else None)
        cloud_tools.set_user_context("u1", "s1", mode="ask", state=state)
        return {tool.name for tool in cloud_tools.get_cloud_tools()}

    return names


def test_the_list_leaves_them_out_for_that_run_and_is_not_shared_with_another():
    source = (Path(__file__).parents[2] / "chat/backend/agent/tools/cloud_tools.py").read_text(encoding="utf-8")
    assert '*([] if makes_monitors else [(terminal_exec, "terminal_exec")])' in source
    assert re.search(r'if .*is_tailscale_connected.* and not makes_monitors:\n\s+tool_functions.append\(\(tailscale_ssh', source)
    assert ":makes_monitors={int(makes_monitors)}" in source


def test_the_run_that_makes_monitors_has_no_terminal_and_no_ssh_and_every_other_run_keeps_them(offered):
    chat = offered(None, background=False)
    assert _SHELLS <= chat
    # Asked for one after another: no run is handed the list another was given.
    for source in ("prediscovery", "monitor_checks", "action"):
        assert _SHELLS <= offered(source)
    made = offered("auto_monitors")
    assert not _SHELLS & made
    assert "trigger_rca" not in made
    assert "read_artifact" in made
    assert _SHELLS <= offered("prediscovery")
