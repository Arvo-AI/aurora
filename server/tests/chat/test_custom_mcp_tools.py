"""Custom MCP dispatcher: what a remote call hands back to the agent and the UI.

Three behaviours, each a regression:

* a result is redacted whatever its size;
* a tool set to ``confirm`` always asks, whatever its server label and tool
  name spell;
* a failed call reads as a failure, not as an empty result, and its text
  carries no credential.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from chat.backend.agent.tools import custom_mcp_tools as cmt
from chat.backend.agent.utils import tool_output_cap
from connectors.mcp_connector.client import MCPAuthError, MCPConnectionError
from utils.auth import command_gate
from utils.cloud import cloud_utils

USER = "user-1"

# Assembled at runtime so no scanner reads this file as holding a credential.
# Shaped like an AWS access key id, which the redaction rules recognise.
FAKE_KEY = "AKIA" + "6ODU7H4ZLXKDNQ3X"
STORED_TOKEN = "tok-" + "9f8e7d6c5b4a39281706"


def _server(label="wiki", tools=("search_pages",), modes=None):
    return {
        "label": label,
        "url": "https://mcp.example.test/mcp",
        "transport": "streamable_http",
        "auth": {"type": "bearer", "token": STORED_TOKEN},
        "tools": [{"name": name, "description": "", "inputSchema": {}} for name in tools],
        "tool_modes": dict(modes or {}),
    }


class _Events:
    """Records what the UI channel was told."""

    def __init__(self):
        self.completions = []
        self.errors = []

    def completion(self, _name, output, status, _call_id):
        self.completions.append((status, output))

    def error(self, _name, message, _call_id=None):
        self.errors.append(message)


@pytest.fixture
def remote(monkeypatch):
    """Register servers and script the remote tool call. Returns a control object."""
    control = SimpleNamespace(servers=[_server()], calls=[], behaviour=None, events=_Events())

    async def fake_call(_url, _auth, _transport, tool_name, arguments, on_refresh=None):
        control.calls.append((tool_name, arguments))
        await asyncio.sleep(0)
        outcome = control.behaviour
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return await outcome()
        return outcome

    monkeypatch.setattr(cmt, "servers_for_user", lambda _uid: control.servers)
    monkeypatch.setattr(cmt, "call", fake_call)
    monkeypatch.setattr(cmt, "update_auth", lambda *_a, **_k: None)

    def run(server="wiki", tool="search_pages", arguments=None, runner=None):
        return cmt._call_tool(
            USER, server, tool, arguments,
            is_background=False, is_pr_review=False, mode="agent",
            send_tool_completion=control.events.completion,
            send_tool_error=control.events.error,
            run_async_in_thread=runner,
        )

    control.run = run
    return control


@pytest.fixture
def thread_runner():
    """The helper the agent really passes in, where it can be imported."""
    mcp_tools = pytest.importorskip("chat.backend.agent.tools.mcp_tools")
    return mcp_tools.run_async_in_thread


# --- redaction ---------------------------------------------------------------


def test_small_result_is_redacted_for_the_model_and_the_ui(remote):
    remote.behaviour = f"config dump\nAWS_ACCESS_KEY_ID={FAKE_KEY}\nregion=us-east-1"

    returned = remote.run()

    assert FAKE_KEY not in returned
    assert "region=us-east-1" in returned
    assert [status for status, _ in remote.events.completions] == ["completed"]
    assert FAKE_KEY not in remote.events.completions[0][1]


def test_oversized_result_is_redacted_even_when_summarising_fails(remote, monkeypatch):
    def broken_summary(*_args, **_kwargs):
        raise RuntimeError("summariser unavailable")

    monkeypatch.setattr(tool_output_cap, "summarize_tool_output_once", broken_summary)
    filler = "line of ordinary log output\n" * 2000
    remote.behaviour = f"AWS_ACCESS_KEY_ID={FAKE_KEY}\n{filler}"
    assert len(remote.behaviour) > tool_output_cap.PASS_THROUGH_CHARS

    returned = remote.run()

    assert FAKE_KEY not in returned
    assert FAKE_KEY not in remote.events.completions[0][1]


# --- confirmation ------------------------------------------------------------


@pytest.fixture
def foreground_chat(monkeypatch):
    """A foreground chat whose org has pre-approved built-in tools.

    Returns the list of confirmation prompts shown; each one is declined.
    """
    state = SimpleNamespace(
        is_background=False, session_id="session-1", org_id="org-1", user_id=USER,
        permitted_tools=set(),
    )
    prompts = []

    def declining_prompt(**kwargs):
        prompts.append(kwargs["tool_name"])
        return command_gate._block("USER_DECLINED", "declined")

    monkeypatch.setattr(cloud_utils, "get_state_context", lambda: state)
    monkeypatch.setattr(cloud_utils, "get_user_context", lambda: {"user_id": USER, "session_id": "session-1"})
    monkeypatch.setattr(cmt, "get_user_context", cloud_utils.get_user_context)
    monkeypatch.setattr(command_gate, "_maybe_refresh_permitted_tools", lambda _state: None)
    monkeypatch.setattr(command_gate, "_prompt_user", declining_prompt)
    return SimpleNamespace(state=state, prompts=prompts)


@pytest.mark.parametrize(
    "label, tool, pre_approved",
    [
        ("github", "push_files", {"mcp_github_push_files"}),
        ("github", "create_issue", {"mcp_github_create_issue"}),
        ("github-create", "issue", {"mcp_github_create_issue"}),
        ("github", "push-files", {"mcp_github_push_files"}),
        ("wiki", "delete_page", {"mcp_*"}),
    ],
)
def test_confirm_tool_asks_even_when_its_name_matches_a_pre_approved_one(
    remote, foreground_chat, label, tool, pre_approved
):
    remote.servers = [_server(label=label, tools=(tool,), modes={tool: "confirm"})]
    foreground_chat.state.permitted_tools = set(pre_approved)

    returned = remote.run(server=label, tool=tool)

    assert len(foreground_chat.prompts) == 1
    assert remote.calls == []
    assert "not approved" in returned


def test_built_in_tool_keeps_its_org_pre_approval(foreground_chat):
    foreground_chat.state.permitted_tools = {"mcp_github_push_files"}

    decision = command_gate.gate_action(
        user_id=USER, tool_name="mcp_github_push_files", summary="push files",
    )

    assert decision.allowed is True
    assert foreground_chat.prompts == []


# --- failures ----------------------------------------------------------------


def _failure(returned):
    """The structured failure a call returned, or fail the test."""
    assert returned.strip() != "[]"
    payload = json.loads(returned)
    assert payload["error"] == "mcp_call_failed"
    return payload


@pytest.mark.parametrize(
    "raised, kind",
    [
        (MCPConnectionError("ConnectError: connection refused"), "connection"),
        (MCPAuthError("The server rejected the credentials (HTTP 401)."), "auth"),
        (ValueError("URL resolves to a non-public address"), "error"),
    ],
)
def test_failed_call_is_reported_as_a_failure_not_an_empty_result(
    remote, thread_runner, raised, kind
):
    remote.behaviour = raised

    payload = _failure(remote.run(runner=thread_runner))

    assert payload["kind"] == kind
    assert payload["server"] == "wiki"
    assert remote.events.errors
    assert "completed" not in [status for status, _ in remote.events.completions]


def test_slow_call_times_out_as_a_failure_without_waiting_for_the_server(
    remote, thread_runner, monkeypatch
):
    stopped = threading.Event()

    async def never_answers():
        try:
            await asyncio.sleep(3)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return "late"

    monkeypatch.setattr(cmt, "CALL_TIMEOUT_SECONDS", 0.2)
    remote.behaviour = never_answers

    started = time.monotonic()
    payload = _failure(remote.run(runner=thread_runner))

    assert payload["kind"] == "timeout"
    assert time.monotonic() - started < 2
    # The call is cancelled, not left running behind the reported failure.
    assert stopped.is_set()
    assert "unknown" in payload["note"]


def test_a_short_stored_token_is_removed_from_failure_text(remote, thread_runner, caplog):
    remote.servers = [{**_server(), "auth": {"type": "bearer", "token": "q7Z!2"}}]
    remote.behaviour = MCPConnectionError("Rejected credential q7Z!2")

    with caplog.at_level("DEBUG"):
        returned = remote.run(runner=thread_runner)

    assert "q7Z!2" not in returned + " ".join(remote.events.errors) + caplog.text


def test_failure_text_carries_no_credential(remote, thread_runner, caplog):
    remote.behaviour = MCPConnectionError(
        "Client error '502 Bad Gateway' for url "
        f"'https://svc:{STORED_TOKEN}@mcp.example.test/mcp?api_key={FAKE_KEY}' "
        f"(sent Authorization: Bearer {STORED_TOKEN}) " + "x" * 5000
    )

    with caplog.at_level("DEBUG"):
        returned = remote.run(runner=thread_runner)

    shown = returned + " ".join(remote.events.errors) + caplog.text
    assert STORED_TOKEN not in shown
    assert FAKE_KEY not in shown
    assert "502 Bad Gateway" in returned
    assert len(returned) < 1000


def test_successful_empty_looking_result_is_still_a_result(remote, thread_runner):
    remote.behaviour = "[]"

    assert remote.run(runner=thread_runner) == "[]"
    assert [status for status, _ in remote.events.completions] == ["completed"]
    assert remote.events.errors == []
