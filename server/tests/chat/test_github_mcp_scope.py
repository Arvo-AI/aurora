"""Exercise process ownership with inert manager doubles and no subprocesses."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture(autouse=True)
def connector_permission(monkeypatch):
    from utils.auth import connector_access
    monkeypatch.setattr(connector_access, "may_use", lambda user, connector: bool(user))


def test_overlapping_actors_get_independent_managers_and_cleanup(monkeypatch):
    from chat.backend.agent.tools import mcp_tools
    instances = []
    async def both():
        ready = asyncio.Event()
        def factory(*, github_owner):
            manager = Mock()
            manager.initialize_mcp_server = AsyncMock(return_value=True)
            async def call(*args):
                if len(instances) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 1)
                return github_owner
            manager.call_mcp_tool = call
            instances.append(manager)
            return manager
        monkeypatch.setattr(mcp_tools, "RealMCPServerManager", factory)
        return await asyncio.gather(*(mcp_tools.call_user_mcp_tool("github", u, "fixture", {})
                                     for u in ("first", "second")))
    assert asyncio.run(both()) == ["first", "second"]
    for manager in instances:
        manager.cleanup.assert_called_once()


def test_failed_init_and_missing_owner_cannot_dispatch(monkeypatch):
    from chat.backend.agent.tools import mcp_tools
    manager = Mock()
    manager.initialize_mcp_server = AsyncMock(return_value=False)
    monkeypatch.setattr(mcp_tools, "RealMCPServerManager", lambda **kw: manager)
    for owner in ("fixture", None):
        with pytest.raises((PermissionError, RuntimeError)):
            asyncio.run(mcp_tools.call_user_mcp_tool("github", owner, "fixture", {}))
    manager.cleanup.assert_called_once()
    manager.call_mcp_tool.assert_not_called()
