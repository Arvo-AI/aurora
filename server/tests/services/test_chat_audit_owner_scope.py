"""The History tab's owner scope: applied in SQL to the list, the counts and the facets."""

from unittest.mock import MagicMock

from services.monitor.chat_audit import ChatFilters, _chat_where, list_chats


def test_owner_scope_is_in_the_where_and_survives_every_skip():
    f = ChatFilters(owner_id="viewer-1", user_id=None)
    for skip in ((), ("user",), ("source",), ("status", "issue", "query")):
        where, params = _chat_where(f, "org-1", skip=skip)
        assert "cs.user_id = %s" in where and "viewer-1" in params, skip


def test_no_owner_scope_by_default():
    where, params = _chat_where(ChatFilters(), "org-1")
    assert "cs.user_id = %s" not in where


def test_every_chat_query_in_a_listing_is_owner_scoped():
    cur = MagicMock()
    cur.fetchone.return_value = (0,)
    cur.fetchall.return_value = []
    cur.description = []
    list_chats(cur, "org-1", ChatFilters(owner_id="viewer-1", query="checkout"))
    chat_queries = [c.args for c in cur.execute.call_args_list if "FROM chat_sessions cs" in c.args[0]]
    assert chat_queries
    for sql, params in chat_queries:
        assert "cs.user_id = %s" in sql and "viewer-1" in params, sql[:120]
