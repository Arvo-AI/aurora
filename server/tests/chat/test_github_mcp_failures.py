import contextvars
from unittest.mock import AsyncMock

from chat.backend.agent.tools import mcp_tools
from chat.backend.agent.tools.github_mcp_utils import call_github_mcp_sync, parse_mcp_response


def test_mcp_worker_preserves_callers_permission_context():
    marker = contextvars.ContextVar("fixture_access", default="unscoped")
    async def current():
        return marker.get()
    token = marker.set("restricted")
    try:
        assert mcp_tools.run_async_in_thread(current(), raise_errors=True) == "restricted"
    finally:
        marker.reset(token)


def test_refused_github_operations_report_errors(monkeypatch):
    deny = AsyncMock(side_effect=PermissionError("Permission denied"))
    monkeypatch.setattr(mcp_tools, "call_user_mcp_tool", deny)
    assert "error" in call_github_mcp_sync("fixture", {}, "member")
    assert "error" in parse_mcp_response({"isError": True, "content": []})
