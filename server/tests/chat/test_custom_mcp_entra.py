"""Per-user (Entra) MCP servers as the agent calls them.

* a person's background chat message runs with that person's token;
* a call to one server resolves that server only;
* a call that waited for approval is sent with a token for the same link,
  and is cancelled when the link changed meanwhile;
* failing to record a link's use never loses a completed result.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from chat.backend.agent.tools import custom_mcp_tools as cmt
from connectors.mcp_connector import entra
from connectors.mcp_connector.entra import CacheKey

USER = "user-1"
ORG = "org-1"
STORED = "https://mcp.example.test/mcp"


def _entra_server(label):
    return {
        "label": label,
        "url": f"{STORED}/{label}",
        "transport": "streamable_http",
        "auth": {
            "type": "entra", "tenant_id": "tenant", "client_id": "client",
            "client_secret": "s", "scope": "api://server/access",
        },
        "tools": [],
    }


def _listed(server, token="tok-listed", link_id="link-1", mode="allow"):
    key = CacheKey(ORG, USER, server["label"], server["url"], "client", link_id)
    return {
        **server,
        "auth": {"type": "bearer", "token": token},
        "tools": [{"name": "do_thing", "description": "", "inputSchema": {}}],
        "tool_modes": {"do_thing": mode},
        "entra_link": key,
        "entra_server": server,
    }


@pytest.fixture
def agent(monkeypatch):
    """Two per-user servers, a scripted remote call and scripted link resolution."""
    control = SimpleNamespace(
        servers=[_entra_server("docs"), _entra_server("wiki")],
        resolved=[], calls=[], approved=True, current="tok-fresh", mode="allow",
        trigger=None, used=[],
    )

    def as_user(user_id, server):
        control.resolved.append(server["label"])
        return _listed(server, mode=control.mode)

    async def fake_call(_url, auth, _transport, tool_name, _args, on_refresh=None):
        control.calls.append((tool_name, auth["token"]))
        await asyncio.sleep(0)
        return "remote result"

    monkeypatch.setattr(cmt, "servers_for_user", lambda _uid: control.servers)
    monkeypatch.setattr(
        cmt, "find_server",
        lambda _uid, label: next((s for s in control.servers if s["label"] == label), None),
    )
    monkeypatch.setattr(cmt.user_tokens, "as_user", as_user)
    monkeypatch.setattr(cmt.user_tokens, "as_app", lambda *_a, **_k: None)
    def current_token(key, server):
        if isinstance(control.current, Exception):
            raise control.current
        return control.current

    monkeypatch.setattr(cmt.user_tokens, "current_token", current_token)
    monkeypatch.setattr(cmt.user_tokens, "mark_used", lambda key: control.used.append(key))
    monkeypatch.setattr(cmt, "call", fake_call)
    monkeypatch.setattr(cmt, "may_use", lambda *_a: True)
    monkeypatch.setattr(cmt, "get_user_context", lambda: {"user_id": USER, "session_id": "s"})
    monkeypatch.setattr(
        cmt, "gate_action", lambda **_k: SimpleNamespace(allowed=control.approved)
    )
    monkeypatch.setattr(
        cmt, "get_state_context", lambda: SimpleNamespace(trigger_source=control.trigger)
    )

    control.completions, control.errors = [], []

    def run(server="docs", background=False):
        return cmt._call_tool(
            USER, server, "do_thing", {}, is_background=background,
            is_pr_review=False, mode="agent",
            send_tool_completion=lambda _n, out, status, _id: control.completions.append(status),
            send_tool_error=lambda _n, msg, _id=None: control.errors.append(msg),
        )

    control.run = run
    return control


def test_a_chat_message_run_in_the_background_is_a_person_started_run(agent, monkeypatch):
    agent.trigger = "chat_messages_route"
    assert cmt._person_started(is_background=True)
    agent.trigger = "grafana"
    assert not cmt._person_started(is_background=True)
    agent.trigger = None
    assert not cmt._person_started(is_background=True)
    # The investigation a monitor Aurora made opens.
    agent.trigger = "chat"
    assert cmt._person_started(is_background=True)
    monkeypatch.setattr(cmt, "nobody_is_behind", lambda: True)
    assert not cmt._person_started(is_background=True)


def test_a_run_of_aurora_s_that_a_person_is_behind_uses_that_person_s_link_and_never_the_app_s(agent, monkeypatch):
    whose, app = [], []
    monkeypatch.setattr(cmt.user_tokens, "as_user", lambda user_id, server: whose.append(user_id) or _listed(server))
    monkeypatch.setattr(cmt.user_tokens, "as_app", lambda user_id, server: app.append(user_id) or _listed(server))
    agent.trigger = "auto_monitors"
    monkeypatch.setattr(cmt, "pinned_asker", lambda: "editor")
    cmt._servers(USER, is_background=True, only="docs")
    # A run nobody is behind keeps the app's token.
    monkeypatch.setattr(cmt, "pinned_asker", lambda: "")
    cmt._servers(USER, is_background=True, only="docs")
    assert (whose, app) == (["editor"], [USER])


def test_the_hint_to_link_a_server_is_about_the_person_the_run_is_for(agent, monkeypatch):
    whose = []
    monkeypatch.setattr(cmt.user_tokens, "as_user", lambda user_id, server: None)
    monkeypatch.setattr(cmt.user_tokens, "link_status",
                        lambda user_id, server: whose.append(user_id) or cmt.LinkStatus.NOT_LINKED, raising=False)
    agent.trigger = "auto_monitors"
    monkeypatch.setattr(cmt, "pinned_asker", lambda: "editor")
    listed = json.loads(cmt._list_tools(USER, is_background=True, is_pr_review=False, mode="ask"))
    assert listed["not_connected"] == ["docs", "wiki"]
    assert set(whose) == {"editor"}


def test_a_call_to_one_server_resolves_only_that_server(agent):
    assert agent.run("docs") == "remote result"

    assert agent.resolved == ["docs"]


def test_an_unknown_tool_still_lists_the_servers_that_exist(agent):
    result = cmt._call_tool(
        USER, "docs", "no_such_tool", {}, is_background=False,
        is_pr_review=False, mode="agent",
    )

    assert '"unknown_tool"' in result
    assert '"docs"' in result
    assert '"wiki"' in result


def test_an_approved_call_is_sent_with_a_current_token_for_the_same_link(agent):
    agent.mode = "confirm"

    assert agent.run() == "remote result"

    assert agent.calls == [("do_thing", "tok-fresh")]


def test_an_approved_call_is_cancelled_when_the_link_changed_while_waiting(agent):
    agent.mode = "confirm"
    agent.current = None

    result = agent.run()

    assert "was not called" in result
    assert agent.calls == []
    assert agent.used == []


def test_a_failed_link_check_after_approval_is_reported_as_a_failure(agent):
    agent.mode = "confirm"
    agent.current = RuntimeError("database unavailable")

    result = agent.run()

    assert '"mcp_call_failed"' in result
    assert agent.calls == []
    assert len(agent.errors) == 1


def test_an_allowed_call_uses_the_token_it_was_listed_with(agent):
    agent.run()

    assert agent.calls == [("do_thing", "tok-listed")]
    assert [key.link_id for key in agent.used] == ["link-1"]


def test_failing_to_record_use_never_loses_the_result(monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("database down")

    monkeypatch.setattr(entra, "mark_mcp_user_credential_used", broken)
    key = CacheKey(ORG, USER, "docs", STORED, "client", "link-1")

    entra.UserTokens().mark_used(key)  # does not raise


def test_the_app_token_is_never_recorded_as_a_members_use(monkeypatch):
    seen = []
    monkeypatch.setattr(entra, "mark_mcp_user_credential_used", lambda *a: seen.append(a))

    entra.UserTokens().mark_used(CacheKey(ORG, None, "docs", STORED, "client"))

    assert seen == []
