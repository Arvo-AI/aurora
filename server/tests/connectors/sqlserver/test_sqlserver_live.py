"""Against a real SQL Server, when one is configured. Skipped otherwise.

    AURORA_SQLSERVER_TEST="read|write|narrow,host,port,database,login,password"

Compose allows private hosts; set ``CONNECTOR_ALLOW_PRIVATE_TARGETS=true`` here
too when the server has a private address.

The login should be able to read a table named ``orders`` with an ``id`` and a
``status`` column. Run them with a read-only login (``read``), with one that can
write (``write``), which also needs CREATE TABLE and ALTER on its schema, and with
one that only has a grant on one table or procedure (``narrow``). The first field
says which the login is; the tests check that Aurora reports it the same way, and
skip those meant for another kind.
"""

import os

import pytest

from connectors.sqlserver_connector import client

pytest.importorskip("pyodbc")
_SETTING = os.environ.get("AURORA_SQLSERVER_TEST", "")
pytestmark = pytest.mark.skipif(not _SETTING, reason="AURORA_SQLSERVER_TEST is not set")


_MODE = _SETTING.split(",", 1)[0]


@pytest.fixture
def target():
    _, host, port, database, login, password = _SETTING.split(",", 5)
    return client.Target(host, int(port), database, login, password, trust_server_certificate=True)


def test_a_run_after_a_compile_check_still_returns_rows(target):
    # The compile check's pooled session carried NOEXEC into the next run once.
    assert client.compile_error(target, "SELECT id FROM orders WHERE id <= @max_id", ["max_id"]) is None
    conn = client.connect(target, 5)
    try:
        result = client.run(conn, "SELECT id FROM orders WHERE id <= @max_id ORDER BY id", {"max_id": "2"}, 10)
    finally:
        conn.close()
    assert result["rows"] == [[1], [2]]


def test_the_timeout_stops_a_slow_query(target):
    conn = client.connect(target, 1)
    try:
        with pytest.raises(client.SQLServerError) as raised:
            client.run(conn, "WAITFOR DELAY '00:00:05'; SELECT 1", {}, 10)
    finally:
        conn.close()
    assert raised.value.kind == "timeout"


needs_write = pytest.mark.skipif(_MODE != "write", reason="needs a login that can write")


def test_the_login_is_reported_as_what_it_is(target):
    assert _MODE in ("read", "write", "narrow")
    assert (client.probe(target)["write_right"] is None) is (_MODE == "read")
    conn = client.connect(target, 5)
    try:
        assert (client.write_right(conn) is None) is (_MODE == "read")
    finally:
        conn.close()


def test_a_missing_table_does_not_compile(target):
    problem = client.compile_error(target, "SELECT id FROM aurora_no_such_table WHERE id = @id", ["id"])
    assert problem == "Invalid object name 'aurora_no_such_table'."
    # A temp table cannot be looked up ahead of the run, and is not a reason to refuse.
    assert client.compile_error(target, "CREATE TABLE #t (a int); INSERT #t VALUES (1); SELECT a FROM #t", []) is None


@pytest.mark.parametrize("line_end", ["\r", "\n", "\r\n"])
def test_a_comment_ends_where_the_editor_says_it_does(target, line_end):
    # The editor reads the word after a bare CR as code: so does SQL Server.
    conn = client.connect(target, 5)
    try:
        result = client.run(conn, f"SELECT 1 AS a -- note{line_end}, 2 AS b", {}, 10)
    finally:
        conn.close()
    assert result["columns"] == ["a", "b"]


def _count(target, sql):
    conn = client.connect(target, 5)
    try:
        return client.run(conn, sql, {}, 10)["rows"][0][0]
    finally:
        conn.close()


@needs_write
def test_no_change_a_run_makes_is_kept(target):
    conn = client.connect(target, 5)
    try:
        # The rows come back from inside the transaction...
        result = client.run(conn, (
            "UPDATE orders SET status = 'changed' WHERE id <= 3; "
            "CREATE TABLE aurora_live_probe (x INT); "
            "SELECT COUNT(*) FROM orders WHERE status = 'changed'"
        ), {}, 10)
    finally:
        conn.close()
    assert result["rows"] == [[3]]
    # ...and none of it is kept, the new table included.
    assert _count(target, "SELECT COUNT(*) FROM orders WHERE status = 'changed'") == 0
    assert _count(target, "SELECT COUNT(*) FROM sys.tables WHERE name = 'aurora_live_probe'") == 0


@needs_write
def test_a_rollback_inside_the_query_does_not_let_later_changes_stay(target):
    conn = client.connect(target, 5)
    try:
        # The first UPDATE opens the run's transaction and the ROLLBACK ends it; the
        # second opens a new one, which the run's own rollback ends.
        result = client.run(conn, (
            "UPDATE orders SET status = 'changed' WHERE id = 2; ROLLBACK; "
            "UPDATE orders SET status = 'changed' WHERE id = 1; SELECT 1"
        ), {}, 10)
    finally:
        conn.close()
    assert result["rows"] == [[1]]
    assert _count(target, "SELECT COUNT(*) FROM orders WHERE status = 'changed'") == 0


def test_an_error_after_the_rows_fails_the_run(target):
    conn = client.connect(target, 5)
    try:
        with pytest.raises(client.SQLServerError) as raised:
            client.run(conn, "SELECT 1 AS value; THROW 50000, 'failed after the rows', 1;", {}, 10)
    finally:
        conn.close()
    assert raised.value.message == "failed after the rows"


def test_a_large_value_arrives_cut(target):
    conn = client.connect(target, 5)
    try:
        result = client.run(conn, "SELECT REPLICATE(CAST(N'x' AS nvarchar(max)), 100000)", {}, 10)
    finally:
        conn.close()
    assert result["rows"] == [["x" * client.MAX_CELL_CHARS + "…"]]


@pytest.mark.parametrize("sql", [
    # Four bytes a character in UTF-16; the leading letter puts the cut inside one.
    "SELECT N'a' + REPLICATE(CAST(N'\U0001F600' AS nvarchar(max)), 5000)",
    # Three bytes a character in UTF-8.
    "SELECT REPLICATE(CAST(N'\u4e00' COLLATE Latin1_General_100_CI_AS_SC_UTF8 AS varchar(max)), 9000)",
])
def test_a_large_multibyte_value_still_shows_it_was_cut(target, sql):
    conn = client.connect(target, 5)
    try:
        value = client.run(conn, sql, {}, 10)["rows"][0][0]
    finally:
        conn.close()
    assert len(value) == client.MAX_CELL_CHARS + 1
    assert value.endswith("…")
