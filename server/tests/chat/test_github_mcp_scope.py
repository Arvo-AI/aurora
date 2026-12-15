"""Exercise process ownership and reuse with inert manager doubles and no subprocesses."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture(autouse=True)
def connector_permission(monkeypatch):
    from utils.auth import connector_access
    monkeypatch.setattr(connector_access, "may_use", lambda user, connector: bool(user))


@pytest.fixture
def tools(monkeypatch):
    """The module with an empty process table and no background cleanup thread."""
    from chat.backend.agent.tools import mcp_tools
    monkeypatch.setattr(mcp_tools._GitHubProcesses, "_reap_forever", lambda self: None)
    monkeypatch.setattr(mcp_tools, "_github_processes", mcp_tools._GitHubProcesses())
    return mcp_tools


class Managers(list):
    set_token = None


def managers(monkeypatch, tools, *, token="fixture-token", starts=True):
    """Replace the manager class. Returns the list each new double is appended to."""
    made = Managers()
    def factory(*, github_owner):
        manager = Mock(owner=github_owner, alive=False)
        manager.get_credentials_for_server = Mock(side_effect=lambda *a: {"GITHUB_PERSONAL_ACCESS_TOKEN": token_now[0]})
        async def initialize(*args, **kwargs):
            manager.alive = starts
            return starts
        manager.initialize_mcp_server = AsyncMock(side_effect=initialize)
        manager.process_alive = Mock(side_effect=lambda _server: manager.alive)
        manager.cleanup = Mock(side_effect=lambda: setattr(manager, "alive", False))
        manager.call_mcp_tool = AsyncMock(side_effect=lambda *a: github_owner)
        made.append(manager)
        return manager
    token_now = [token]
    monkeypatch.setattr(tools, "RealMCPServerManager", factory)
    made.set_token = lambda value: token_now.__setitem__(0, value)
    return made


def call(tools, user, tool="fixture"):
    return asyncio.run(tools.call_user_mcp_tool("github", user, tool, {}))


def test_each_user_gets_their_own_process_and_keeps_it_between_calls(monkeypatch, tools):
    made = managers(monkeypatch, tools)
    assert [call(tools, "first"), call(tools, "second"), call(tools, "first"), call(tools, "first")] == [
        "first", "second", "first", "first"]
    assert [m.owner for m in made] == ["first", "second"]
    for manager in made:
        manager.initialize_mcp_server.assert_awaited_once()
        assert manager.alive


def test_overlapping_calls_by_one_user_take_turns_and_two_users_do_not_wait(monkeypatch, tools):
    made = managers(monkeypatch, tools)
    running, most = {}, {}
    async def both():
        release = asyncio.Event()
        async def slow(owner):
            running[owner] = running.get(owner, 0) + 1
            most[owner] = max(most.get(owner, 0), running[owner])
            if len(running) == 2:
                release.set()   # both users are inside a call at the same time
            await asyncio.wait_for(release.wait(), 2)
            await asyncio.sleep(0.01)
            running[owner] -= 1
            return owner
        original = tools.RealMCPServerManager
        def factory(*, github_owner):
            manager = original(github_owner=github_owner)
            manager.call_mcp_tool = lambda *a: slow(github_owner)
            return manager
        monkeypatch.setattr(tools, "RealMCPServerManager", factory)
        return await asyncio.gather(*(tools.call_user_mcp_tool("github", user, "fixture", {})
                                     for user in ("first", "first", "second", "first")))
    assert asyncio.run(both()) == ["first", "first", "second", "first"]
    assert most == {"first": 1, "second": 1}
    assert len(made) == 2


def test_an_idle_process_is_stopped_and_the_next_call_starts_a_new_one(monkeypatch, tools):
    made = managers(monkeypatch, tools)
    call(tools, "first")
    tools._github_processes.reap()
    assert made[0].alive, "a process used a moment ago is kept"
    monkeypatch.setattr(tools, "GITHUB_MCP_IDLE_SECONDS", 0)
    tools._github_processes.reap()
    assert not made[0].alive
    call(tools, "first")
    assert len(made) == 2 and made[1].alive


def test_a_changed_or_missing_credential_never_reuses_the_old_process(monkeypatch, tools):
    made = managers(monkeypatch, tools)
    call(tools, "first")
    made.set_token("another-token")
    call(tools, "first")
    assert made[0].initialize_mcp_server.await_count == 2 and made[0].cleanup.called
    made.set_token("")
    with pytest.raises(RuntimeError):
        call(tools, "first")
    assert not made[0].alive
    assert made[0].call_mcp_tool.await_count == 2


def test_removed_access_stops_the_running_process(monkeypatch, tools):
    from utils.auth import connector_access
    made = managers(monkeypatch, tools)
    call(tools, "first")
    monkeypatch.setattr(connector_access, "may_use", lambda user, connector: False)
    with pytest.raises(PermissionError):
        call(tools, "first")
    assert not made[0].alive
    assert made[0].call_mcp_tool.await_count == 1


def test_a_call_that_never_returns_has_its_process_ended(monkeypatch, tools):
    made = managers(monkeypatch, tools)
    call(tools, "first")
    entry = tools._github_processes.get("first")
    assert entry.lock.acquire(blocking=False)
    entry.busy_since = tools.time.monotonic() - tools.GITHUB_MCP_CALL_SECONDS - 1
    tools._github_processes.reap()
    made[0].kill_process.assert_called_once_with("github")
    entry.lock.release()


def test_failed_init_and_missing_owner_cannot_dispatch(monkeypatch, tools):
    made = managers(monkeypatch, tools, starts=False)
    for owner in ("fixture", None):
        with pytest.raises((PermissionError, RuntimeError)):
            call(tools, owner)
    assert len(made) == 1
    assert made[0].cleanup.called and not made[0].alive
    made[0].call_mcp_tool.assert_not_called()


def test_a_real_manager_reports_a_dead_process_and_ends_one_without_waiting(tools):
    manager = tools.RealMCPServerManager(github_owner="fixture")
    assert not manager.process_alive("github")
    process = Mock(poll=Mock(return_value=None))
    manager.server_processes["github"] = {"process": process, "pid": 1}
    assert manager.process_alive("github")
    manager.kill_process("github")
    process.kill.assert_called_once()
    process.poll.return_value = -9
    assert not manager.process_alive("github")
