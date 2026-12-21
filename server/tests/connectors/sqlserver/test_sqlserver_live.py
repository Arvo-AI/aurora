"""Against a real SQL Server, when one is configured. Skipped otherwise.

    AURORA_SQLSERVER_TEST="host,port,database,login,password"

The login should be able to read a table named ``orders`` with an ``id`` column,
and should not be able to delete from it.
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


def test_the_read_only_login_is_reported_as_read_only(target):
    assert client.probe(target)["can_write"] is False


def test_an_error_after_the_rows_fails_the_run(target):
    conn = client.connect(target, 5)
    try:
        with pytest.raises(client.SQLServerError) as raised:
            client.run(conn, "SELECT 1 AS value; THROW 50000, 'failed after the rows', 1;", {}, 10)
    finally:
        conn.close()
    assert raised.value.message == "failed after the rows"
