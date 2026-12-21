"""Against a real SQL Server, when one is configured. Skipped otherwise.

    AURORA_SQLSERVER_TEST="host,port,database,login,password"

The login should be able to read a table named ``orders`` with an ``id`` and a
``status`` column. Run them once with a read-only login and once with one that
can write: each kind skips the tests meant for the other.
"""

import os

import pytest

from connectors.sqlserver_connector import client

pytest.importorskip("pyodbc")
_SETTING = os.environ.get("AURORA_SQLSERVER_TEST", "")
pytestmark = pytest.mark.skipif(not _SETTING, reason="AURORA_SQLSERVER_TEST is not set")


@pytest.fixture
def target():
    host, port, database, login, password = _SETTING.split(",", 4)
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


@pytest.fixture
def can_write(target):
    return client.probe(target)["can_write"]


def test_the_read_only_login_is_reported_as_read_only(target, can_write):
    if can_write:
        pytest.skip("needs a read-only login")
    assert can_write is False


def _count(target, sql):
    conn = client.connect(target, 5)
    try:
        return client.run(conn, sql, {}, 10)["rows"][0][0]
    finally:
        conn.close()


def test_no_change_a_run_makes_is_kept(target, can_write):
    if not can_write:
        pytest.skip("needs a login that can write")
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


def test_a_rollback_inside_the_query_does_not_let_later_changes_stay(target, can_write):
    if not can_write:
        pytest.skip("needs a login that can write")
    conn = client.connect(target, 5)
    try:
        # The UPDATE opens a new transaction, which the run's rollback ends.
        result = client.run(conn, "ROLLBACK; UPDATE orders SET status = 'changed' WHERE id = 1; SELECT 1", {}, 10)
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
