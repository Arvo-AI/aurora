"""A saved conversation is built from the chat's own messages."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from langchain_core.messages import AIMessage, HumanMessage

from chat.backend.agent.utils.persistence.context_manager import ContextManager


def test_each_session_saves_its_own_messages(monkeypatch):
    saved = {}
    cursor = MagicMock(rowcount=1)
    cursor.execute.side_effect = lambda sql, params: saved.update({params[2]: json.loads(params[0])})
    pool = MagicMock()
    pool.get_user_connection.return_value.__enter__.return_value.cursor.return_value = cursor
    monkeypatch.setattr("utils.db.connection_pool.db_pool", pool)
    monkeypatch.setattr(
        "utils.auth.stateless_auth.set_rls_context", lambda cursor, conn, user_id, **kwargs: f"org-{user_id}",
    )

    store = {}
    manager = ContextManager()
    manager.cache.redis_client = SimpleNamespace(
        get=store.get, setex=lambda key, ttl, value: store.update({key: value}),
    )
    monkeypatch.setattr(ContextManager, "_instance", manager, raising=False)

    conversations = {
        f"session-{n}": [f"Question {n}", f"Answer {n}", "Thanks"] for n in (1, 2)
    }
    for session_id, (question, answer, last) in conversations.items():
        messages = [HumanMessage(content=question), AIMessage(content=answer), HumanMessage(content=last)]
        assert ContextManager.save_context_history(session_id, f"user-of-{session_id}", messages)

    assert {
        session_id: [message["content"] for message in messages] for session_id, messages in saved.items()
    } == conversations
