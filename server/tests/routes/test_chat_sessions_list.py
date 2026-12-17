"""GET /chat_api/sessions must count messages in SQL, not ship them.

Selecting the whole ``messages`` JSONB for every session just to take its
length made the list cost proportional to total chat history.
"""

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from flask import Flask



@pytest.fixture
def run_list(monkeypatch):
    # config.rate_limiting refuses to import without a Redis URL
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    import routes.chat_routes as chat_routes

    def _run(rows, query_string=""):
        cursor = MagicMock()
        cursor.fetchall.return_value = rows
        conn = MagicMock()
        conn.cursor.return_value = cursor
        monkeypatch.setattr(chat_routes, "connect_to_db_as_user", lambda: conn)
        monkeypatch.setattr(chat_routes, "set_rls_context", lambda *a, **k: None)
        monkeypatch.setattr(chat_routes, "get_org_id_from_request", lambda: "org-1")

        # Strip the limiter and RBAC wrappers (the real limiter is installed locally)
        handler = chat_routes.get_chat_sessions
        while hasattr(handler, "__wrapped__"):
            handler = handler.__wrapped__
        app = Flask(__name__)
        with app.test_request_context(f"/sessions{query_string}"):
            response, status = handler("uid-self")
        return response.get_json(), status, cursor

    return _run


def _row(count, owner="uid-self"):
    now = datetime(2026, 1, 1)
    return ("sess-1", "Title", now, now, count, {}, "active", owner, None)


@pytest.mark.parametrize("query", ["", "?scope=org"])
def test_query_counts_in_sql_and_never_selects_messages(run_list, query):
    _, _, cursor = run_list([], query)

    sql = cursor.execute.call_args.args[0]
    assert "jsonb_array_length(cs.messages)" in sql
    assert "THEN jsonb_array_length" in sql
    # The payload column must not be selected as a bare value
    assert "ELSE cs.messages END" not in sql


def test_message_count_comes_from_the_row(run_list):
    body, status, _ = run_list([_row(7), _row(0)])

    assert status == 200
    assert [s["message_count"] for s in body["sessions"]] == [7, 0]


def test_null_count_is_zero(run_list):
    body, _, _ = run_list([_row(None)])

    assert body["sessions"][0]["message_count"] == 0


# ---- titles are cut to the column's width ------------------------------------

@pytest.fixture
def chat_routes(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    import routes.chat_routes as chat_routes

    cursor = MagicMock()
    cursor.fetchone.return_value = ("sess-1", "active")
    conn = MagicMock()
    conn.cursor.return_value = cursor
    monkeypatch.setattr(chat_routes, "connect_to_db_as_user", lambda: conn)
    monkeypatch.setattr(chat_routes, "set_rls_context", lambda *a, **k: None)
    monkeypatch.setattr(chat_routes, "get_org_id_from_request", lambda: "org-1")
    chat_routes.cursor = cursor
    return chat_routes


def _unwrapped(handler):
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__
    return handler


def _stored_title(cursor, statement):
    sql, params = next(c.args for c in cursor.execute.call_args_list if statement in c.args[0])
    return next(p for p in params if isinstance(p, str) and p.startswith("Why"))


def test_creating_a_chat_cuts_a_title_longer_than_the_column(chat_routes, monkeypatch):
    import utils.auth.viewer_run as viewer_run
    monkeypatch.setattr(viewer_run, "viewer_may_run", lambda *a: True)

    with Flask(__name__).test_request_context("/sessions", method="POST", json={"title": "Why " + "x" * 400}):
        response, status = _unwrapped(chat_routes.create_chat_session)("uid-self")

    assert status == 201
    assert len(response.get_json()["title"]) == 255
    assert len(_stored_title(chat_routes.cursor, "INSERT INTO chat_sessions")) == 255


def test_renaming_a_chat_cuts_a_title_longer_than_the_column(chat_routes):
    # The handler reads the session's status, then the updated session.
    chat_routes.cursor.fetchone.side_effect = [
        ("sess-1", "active"),
        ("sess-1", "Why it broke", [], None, None, {}, "active"),
    ]
    with Flask(__name__).test_request_context("/sessions/sess-1", method="PUT", json={"title": "Why " + "x" * 400}):
        response, status = _unwrapped(chat_routes.update_chat_session)("uid-self", "sess-1")

    assert status == 200
    assert response.get_json()["title"] == "Why it broke"
    assert len(_stored_title(chat_routes.cursor, "UPDATE chat_sessions")) == 255


def test_a_title_that_fits_is_stored_as_the_user_wrote_it(chat_routes):
    # Its spacing included: "New Chat" is the default the server may replace,
    # and "New  Chat" is a name somebody chose.
    assert chat_routes._fit_user_title("New  Chat") == "New  Chat"
    spaced = "a  " * 60  # longer than an auto-generated title, shorter than the column
    assert chat_routes._fit_user_title(spaced) == spaced
