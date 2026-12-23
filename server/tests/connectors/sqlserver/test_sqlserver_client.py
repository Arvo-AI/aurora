"""The SQL Server client: connection string, parameters, limits and error wording.

pyodbc needs the ODBC driver manager, which a test runner may not have, so a
stand-in module is installed for each test.
"""

import sys
import types

import pytest

from connectors.sqlserver_connector import client


class FakeError(Exception):
    pass


class FakeCursor:
    def __init__(self, sets=None, error=None, later_error=None):
        # Each result set is (description or None, rows).
        self.sets = list(sets or [])
        self.error = error
        # Raised on reaching the next result, as the driver reports a later statement's error.
        self.later_error = later_error
        self.executed = []
        self.cancelled = False
        self.closed = False
        self.fetch_sizes = []

    def execute(self, statement, values=None):
        self.executed.append((statement, values))
        if self.error:
            raise self.error

    @property
    def description(self):
        return self.sets[0][0] if self.sets else None

    def nextset(self):
        if self.later_error:
            raise self.later_error
        self.sets.pop(0)
        return bool(self.sets)

    def fetchmany(self, size):
        self.fetch_sizes.append(size)
        return self.sets[0][1][:size]

    def cancel(self):
        self.cancelled = True

    def close(self):
        self.closed = True


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.autocommit = True
        self.rolled_back = False
        self.converters = {}

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rolled_back = True

    def add_output_converter(self, sql_type, convert):
        self.converters[sql_type] = convert


@pytest.fixture(autouse=True)
def resolved(monkeypatch):
    # No DNS in tests: every host resolves to one private address.
    seen = []

    def resolve(host, port, **kwargs):
        seen.append((host, port, kwargs))
        return ["10.0.0.5"]

    monkeypatch.setattr(client, "checked_addresses", resolve)
    return seen


@pytest.fixture(autouse=True)
def fake_pyodbc(monkeypatch):
    module = types.ModuleType("pyodbc")
    module.Error = FakeError
    module.SQL_WCHAR, module.SQL_WVARCHAR, module.SQL_WLONGVARCHAR = -8, -9, -10
    monkeypatch.setitem(sys.modules, "pyodbc", module)
    return module


TARGET = client.Target(host="db.internal", port=1433, database="orders", username="reader", password="p;w}d")


def test_every_value_is_braced_so_a_semicolon_cannot_add_a_keyword():
    text = client.connection_string(TARGET)
    assert "PWD={p;w}}d};" in text
    assert "SERVER={tcp:db.internal,1433};" in text
    assert "Encrypt=yes;" in text
    assert "TrustServerCertificate=no;" in text


def test_trusting_the_certificate_is_opt_in():
    trusting = client.Target(**{**TARGET.__dict__, "trust_server_certificate": True})
    assert "TrustServerCertificate=yes;" in client.connection_string(trusting)


@pytest.mark.parametrize("host", ["db.internal", "10.0.0.5", "orders.abc.eu-west-1.rds.amazonaws.com"])
def test_host_names_and_addresses_are_accepted(host):
    assert client.valid_host(host)


@pytest.mark.parametrize("host", ["", "db;Trusted_Connection=yes", "db\\instance", "db,1433", "-db", "db internal"])
def test_anything_else_in_the_host_is_refused(host):
    assert not client.valid_host(host)


def test_parameters_are_declared_and_passed_as_values_never_as_sql():
    statement, values = client._statement("SELECT * FROM t WHERE id = @id", {"id": "1; DROP TABLE t"})
    assert statement == "EXEC sp_executesql ?, ?, @id = ?"
    assert values == ["SELECT * FROM t WHERE id = @id", "@id nvarchar(4000)", "1; DROP TABLE t"]


def test_a_parameter_name_that_is_not_an_identifier_is_refused():
    with pytest.raises(client.SQLServerError):
        client._statement("SELECT 1", {"id = 1; --": "x"})


def test_run_returns_the_first_result_set_that_has_columns():
    cursor = FakeCursor(sets=[(None, []), ([("id",), ("status",)], [(1, "open"), (2, "done")])])
    result = client.run(FakeConn(cursor), "SET NOCOUNT ON; SELECT id, status FROM t", {}, row_limit=10)
    assert result == {"columns": ["id", "status"], "rows": [[1, "open"], [2, "done"]], "row_count": 2, "truncated": False}
    assert cursor.closed


def test_every_run_turns_noexec_off_first():
    # A pooled session can come back from a compile check with NOEXEC still on.
    cursor = FakeCursor(sets=[([("id",)], [(1,)])])
    client.run(FakeConn(cursor), "SELECT 1 AS id", {}, row_limit=10)
    assert cursor.executed[0] == ("SET NOEXEC OFF", None)


def test_run_stops_at_the_row_limit_and_says_so():
    rows = [(i,) for i in range(10)]
    cursor = FakeCursor(sets=[([("id",)], rows)])
    result = client.run(FakeConn(cursor), "SELECT id FROM t", {}, row_limit=3)
    assert cursor.fetch_sizes == [4]
    assert result["rows"] == [[0], [1], [2]]
    assert result["truncated"] is True
    assert cursor.cancelled


def test_a_query_with_no_result_set_returns_no_rows():
    cursor = FakeCursor(sets=[(None, [])])
    assert client.run(FakeConn(cursor), "UPDATE t SET x = 1", {}, 10)["rows"] == []


def test_the_driver_timeout_is_reported_as_a_timeout():
    cursor = FakeCursor(error=FakeError("HYT00", "[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Query timeout expired (0) (SQLExecDirectW)"))
    conn = FakeConn(cursor)
    with pytest.raises(client.SQLServerError) as raised:
        client.run(conn, "WAITFOR DELAY '00:01:00'", {}, 10)
    assert raised.value.kind == "timeout"


def test_every_run_is_rolled_back_whatever_the_outcome():
    ok = FakeConn(FakeCursor(sets=[([("id",)], [(1,)])]))
    client.run(ok, "SELECT 1", {}, 10)
    failed = FakeConn(FakeCursor(error=FakeError("42000", "[SQL Server]boom (1)")))
    with pytest.raises(client.SQLServerError):
        client.run(failed, "SELECT 1", {}, 10)
    for conn in (ok, failed):
        assert conn.autocommit is False
        assert conn.rolled_back is True


def test_an_error_after_the_rows_fails_the_run():
    error = FakeError("42000", "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]failed (50000) (SQLMoreResults)")
    cursor = FakeCursor(sets=[([("value",)], [(1,)])], later_error=error)
    conn = FakeConn(cursor)
    with pytest.raises(client.SQLServerError) as raised:
        client.run(conn, "SELECT 1 AS value; THROW 50000, 'failed', 1;", {}, 10)
    assert raised.value.message == "failed"


def test_a_sql_error_shows_sql_servers_own_message():
    cursor = FakeCursor(error=FakeError(
        "42S22", "[42S22] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Invalid column name 'nope'. (207) (SQLExecDirectW)",
    ))
    conn = FakeConn(cursor)
    with pytest.raises(client.SQLServerError) as raised:
        client.run(conn, "SELECT nope FROM t", {}, 10)
    assert raised.value.kind == "sql"
    assert raised.value.message == "Invalid column name 'nope'."


def test_a_failed_login_never_repeats_the_driver_text(fake_pyodbc):
    def refuse(*_args, **_kwargs):
        raise FakeError("28000", "[28000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Login failed for user 'reader'. (18456)")

    fake_pyodbc.connect = refuse
    with pytest.raises(client.SQLServerError) as raised:
        client.connect(TARGET, 30)
    assert raised.value.kind == "auth"
    assert "p;w}d" not in raised.value.message


def test_an_untrusted_certificate_says_how_to_connect_anyway(fake_pyodbc):
    def refuse(*_args, **_kwargs):
        raise FakeError("08001", "[08001] [Microsoft][ODBC Driver 18 for SQL Server]SSL Provider: certificate verify failed (-1)")

    fake_pyodbc.connect = refuse
    with pytest.raises(client.SQLServerError) as raised:
        client.connect(TARGET, 30)
    assert raised.value.kind == "tls"
    assert "Trust the server certificate" in raised.value.message


def test_an_unreachable_server_names_the_host_and_port(fake_pyodbc):
    def refuse(*_args, **_kwargs):
        raise FakeError("HYT00", "[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Login timeout expired (0)")

    fake_pyodbc.connect = refuse
    with pytest.raises(client.SQLServerError) as raised:
        client.connect(TARGET, 30)
    assert raised.value.kind == "network"
    assert "db.internal:1433" in raised.value.message


def test_the_resolved_address_is_used_and_the_certificate_still_names_the_host(fake_pyodbc, resolved):
    strings = []

    class Conn:
        timeout = 0

    def accept(text, **_kwargs):
        strings.append(text)
        return Conn()

    fake_pyodbc.connect = accept
    client.connect(TARGET, 30)
    assert resolved[0][:2] == ("db.internal", 1433)
    assert "SERVER={tcp:10.0.0.5,1433};" in strings[0]
    assert "HostNameInCertificate={db.internal};" in strings[0]


def test_each_address_is_tried_until_one_answers(fake_pyodbc, monkeypatch):
    monkeypatch.setattr(client, "checked_addresses", lambda *_a, **_k: ["10.0.0.5", "10.1.0.5"])
    tried = []

    class Conn:
        timeout = 0

    def connect(text, **_kwargs):
        tried.append(text)
        if "10.0.0.5" in text:
            raise FakeError("HYT00", "[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Login timeout expired (0)")
        return Conn()

    fake_pyodbc.connect = connect
    client.connect(TARGET, 30)
    assert len(tried) == 2


def test_azure_sql_is_reached_by_name_after_its_address_is_checked(fake_pyodbc, resolved):
    strings = []

    class Conn:
        timeout = 0

    def accept(text, **_kwargs):
        strings.append(text)
        return Conn()

    fake_pyodbc.connect = accept
    azure = client.Target(**{**TARGET.__dict__, "host": "orders.database.windows.net"})
    client.connect(azure, 30)
    assert resolved[0][0] == "orders.database.windows.net"
    assert "SERVER={tcp:orders.database.windows.net,1433};" in strings[0]
    assert "HostNameInCertificate" not in strings[0]


def test_a_failed_login_is_not_tried_on_the_next_address(fake_pyodbc, monkeypatch):
    monkeypatch.setattr(client, "checked_addresses", lambda *_a, **_k: ["10.0.0.5", "10.1.0.5"])
    tried = []

    def refuse(text, **_kwargs):
        tried.append(text)
        raise FakeError("28000", "[28000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Login failed for user 'reader'. (18456)")

    fake_pyodbc.connect = refuse
    with pytest.raises(client.SQLServerError) as raised:
        client.connect(TARGET, 30)
    assert raised.value.kind != "network"
    assert len(tried) == 1


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "0.0.0.0"])
def test_loopback_and_link_local_hosts_are_never_contacted(fake_pyodbc, monkeypatch, host):
    from utils.web import outbound

    monkeypatch.setattr(client, "checked_addresses", outbound.checked_addresses)
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    fake_pyodbc.connect = lambda *_a, **_k: pytest.fail("connected")
    with pytest.raises(client.SQLServerError) as raised:
        client.connect(client.Target(**{**TARGET.__dict__, "host": host}), 30)
    assert raised.value.kind == "network"


def test_large_values_are_cut_by_the_server_before_they_are_sent(fake_pyodbc):
    cursor = FakeCursor(sets=[([("x",)], [["a"]])])
    client.run(FakeConn(cursor), "SELECT x FROM t", {}, 10)
    assert (f"SET TEXTSIZE {(client.MAX_CELL_CHARS + 1) * 4}", None) in cursor.executed


def test_a_character_split_by_the_cut_does_not_fail_the_run(fake_pyodbc):
    conn = FakeConn(FakeCursor(sets=[([("x",)], [["a"]])]))
    client.run(conn, "SELECT x FROM t", {}, 10)
    half_an_emoji = "a\U0001F600".encode("utf-16-le")[:-2]
    assert conn.converters[-9](half_an_emoji) == "a\ufffd"
    assert conn.converters[-9](None) is None


def test_the_query_timeout_is_set_on_the_connection(fake_pyodbc):
    class Conn:
        timeout = 0

    fake_pyodbc.connect = lambda *_a, **_k: Conn()
    assert client.connect(TARGET, 17).timeout == 17


def test_values_are_made_safe_to_show():
    import datetime
    import decimal

    assert client._cell(decimal.Decimal("12.3400")) == "12.3400"
    assert client._cell(datetime.datetime(2026, 12, 21, 9, 30)) == "2026-12-21T09:30:00"
    assert client._cell(b"\x01\xab") == "0x01AB"
    assert client._cell("x" * 3000).endswith("…")
    assert len(client._cell("x" * 3000)) == client.MAX_CELL_CHARS + 1


def test_a_missing_table_is_reported_and_other_lookup_errors_are_not(fake_pyodbc):
    class Conn:
        def __init__(self, error):
            self.cursor_ = FakeCursor(error=error)

        def cursor(self):
            return self.cursor_

    missing = FakeError("42S02", "[42S02] [Microsoft][SQL Server]Invalid object name 'dbo.nope'. (208) (SQLExecDirectW)")
    temp = FakeError("42000", "[42000] [Microsoft][SQL Server]The metadata could not be determined. (11526) (SQLExecDirectW)")
    conn = Conn(missing)
    assert client._missing_object(conn, "SELECT * FROM dbo.nope WHERE id = @id", ["id"]) == "Invalid object name 'dbo.nope'."
    statement, values = conn.cursor_.executed[0]
    # The SQL and its declarations travel as values: nothing in them runs.
    assert values == ["SELECT * FROM dbo.nope WHERE id = @id", f"@id nvarchar({client.MAX_PARAM_CHARS})"]
    assert client._missing_object(Conn(temp), "CREATE TABLE #t (a int); SELECT a FROM #t", []) is None


def test_the_refusal_names_the_right_to_take_away():
    message = client.write_login_message("EXECUTE on [dbo].[close_order]")
    assert "EXECUTE on [dbo].[close_order]" in message
    assert "can only read" in message
