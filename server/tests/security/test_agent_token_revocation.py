"""A cluster agent whose token is revoked or expires stops receiving commands and loses its connection."""
import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def handler(monkeypatch):
    if "websockets" not in sys.modules:
        monkeypatch.setitem(sys.modules, "websockets", MagicMock())
    import importlib
    monkeypatch.delitem(sys.modules, "utils.kubectl.agent_ws_handler", raising=False)
    module = importlib.import_module("utils.kubectl.agent_ws_handler")
    module.websockets.exceptions.ConnectionClosed = type("ConnectionClosed", (Exception,), {})
    yield module
    sys.modules.pop("utils.kubectl.agent_ws_handler", None)


class Database:
    """Answers the handler's queries from one token row and records what was run."""

    def __init__(self):
        self.active = True
        self.queries = []

    def connect(self):
        database = self
        cursor = MagicMock()
        def execute(sql, params=None):
            database.queries.append(" ".join(sql.split()))
            text = database.queries[-1]
            if text.startswith("SELECT cluster_name, status, expires_at"):
                cursor.fetchone.return_value = ("sample", "active", None, "user-1", "org-1")
            elif text.startswith("SELECT 1 FROM kubectl_agent_tokens"):
                cursor.fetchone.return_value = (1,) if database.active else None
            elif text.startswith("SELECT c.cluster_id, t.org_id"):
                cursor.fetchone.return_value = ("cluster-1", "org-1") if database.active else None
        cursor.execute = execute
        cursor.__enter__ = lambda self_: cursor
        cursor.__exit__ = lambda *a: False
        conn = MagicMock()
        conn.cursor.return_value = cursor
        return conn


class Socket:
    def __init__(self, messages, on_message=None):
        self.request = MagicMock(headers={"Authorization": "Bearer fixture-token", "X-Cluster-ID": "cluster-1"})
        self._messages, self._on_message = list(messages), on_message
        self.sent, self.close = [], AsyncMock()

    async def send(self, text):
        self.sent.append(json.loads(text))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages or self.close.called:
            raise StopAsyncIteration
        message = self._messages.pop(0)
        if self._on_message:
            self._on_message(len(self.sent))
        return json.dumps(message)


def test_an_agent_is_disconnected_at_the_first_heartbeat_after_its_token_is_revoked(monkeypatch, handler):
    database = Database()
    monkeypatch.setattr(handler, "connect_to_db_as_admin", database.connect)
    def revoke_after_first_ack(sent):
        if sent >= 2:   # 'connected' and one heartbeat_ack have gone out
            database.active = False
    socket = Socket([{"type": "heartbeat"}, {"type": "heartbeat"}, {"type": "heartbeat"}], revoke_after_first_ack)
    asyncio.run(handler.handle_kubectl_agent(socket))
    assert [m["type"] for m in socket.sent] == ["connected", "heartbeat_ack"]
    socket.close.assert_awaited_once()
    assert socket.close.await_args.kwargs["code"] == 1008
    assert "cluster-1" not in handler._agent_websockets
    assert any(q.startswith("UPDATE active_kubectl_connections SET status = 'stale'") for q in database.queries)


def test_an_agent_with_an_active_token_stays_connected(monkeypatch, handler):
    database = Database()
    monkeypatch.setattr(handler, "connect_to_db_as_admin", database.connect)
    socket = Socket([{"type": "heartbeat"}, {"type": "heartbeat"}])
    asyncio.run(handler.handle_kubectl_agent(socket))
    assert [m["type"] for m in socket.sent] == ["connected", "heartbeat_ack", "heartbeat_ack"]
    socket.close.assert_not_awaited()


def test_no_command_is_dispatched_to_a_cluster_whose_token_is_no_longer_active(monkeypatch, handler):
    from utils.auth import stateless_auth
    database = Database()
    monkeypatch.setattr(handler, "connect_to_db_as_admin", database.connect)
    monkeypatch.setattr(stateless_auth, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(stateless_auth, "resolve_org_id", lambda user: "org-1")
    live = object()
    handler._agent_websockets["cluster-1"] = {"websocket": live, "user_id": "user-1"}
    try:
        assert handler.get_agent_websocket_by_cluster("user-1", "cluster-1") is live
        lookup = next(q for q in database.queries if q.startswith("SELECT c.cluster_id, t.org_id"))
        assert "t.status = 'active'" in lookup and "t.expires_at IS NULL OR t.expires_at > NOW()" in lookup
        database.active = False   # revoked, or past its expiry: the query no longer returns the cluster
        assert handler.get_agent_websocket_by_cluster("user-1", "cluster-1") is None
    finally:
        handler._agent_websockets.pop("cluster-1", None)
