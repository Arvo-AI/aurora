"""What Aurora may send to a connected database, and where it may connect.

The database is a customer's own. The statement rule is the first of three
guards (the read-only session and the limits are the others), and the only one
that can be tested without a server.
"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from connectors.postgres_connector import client as pg
from connectors.postgres_connector.client import PostgresError, clean_settings, statement_problem


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "select count(*) from deliveries where received_at >= now() - interval '1 day';",
    "WITH recent AS (SELECT * FROM deliveries WHERE received_at > '2026-01-01') SELECT count(*) FROM recent",
    "(SELECT 1) UNION ALL (SELECT 2)",
    # Words that only look like writes: inside a literal, a quoted name or a comment.
    "SELECT * FROM events WHERE action = 'delete' AND note = 'update; drop table x'",
    'SELECT "update", "delete" FROM audit',
    "SELECT 1 -- insert into nothing\n",
    "SELECT /* update */ 1",
    "SELECT $$ delete from x; $$ AS text",
    "SELECT updated_at, deleted_at, inserted FROM things",
    # An ampersand next to a quoted name is not an escaped name.
    "SELECT 'bu&' || \"col\" FROM things",
])
def test_one_read_is_accepted(sql):
    assert statement_problem(sql) == ""


@pytest.mark.parametrize("sql", [
    "",
    "   ",
    "SHOW server_version",
    "EXPLAIN ANALYZE SELECT 1",
    "DELETE FROM deliveries",
    "UPDATE deliveries SET status = 'x'",
    "INSERT INTO deliveries (id) VALUES (1)",
    "SELECT 1; DELETE FROM deliveries",
    "SELECT 1; SELECT 2",
    "WITH gone AS (DELETE FROM deliveries RETURNING *) SELECT count(*) FROM gone",
    "WITH new AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM new",
    "SELECT * INTO scratch FROM deliveries",
    "COPY deliveries TO PROGRAM 'sh'",
    "SET default_transaction_read_only = off",
    "DO $$ BEGIN PERFORM 1; END $$",
    # Reads that do more than read.
    "SELECT pg_sleep(600)",
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity",
    "SELECT set_config('default_transaction_read_only', 'off', false)",
    "SELECT nextval('orders_id_seq')",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT lo_export(1, '/tmp/x')",
    "SELECT * FROM dblink('host=other', 'select 1') AS t(x int)",
    # Quoting the name does not hide the call.
    'SELECT "pg_sleep"(600)',
    # Nor does spelling it with escapes the database decodes after this check has read it.
    'SELECT U&"pg_c\\0061ncel_backend"(pid) FROM pg_stat_activity',
    'select u&"d\\0061ta" from things',
    # A comment or a literal that is never closed could be hiding the rest.
    "SELECT 'unclosed",
    "SELECT 1 /* never closed",
])
def test_anything_else_is_refused(sql):
    assert statement_problem(sql) != ""


def test_a_statement_too_long_to_read_is_refused():
    assert "longer" in statement_problem("SELECT " + "1," * pg.MAX_STATEMENT_CHARS + "1")


def _settings(**overrides):
    raw = {"name": "Production", "host": "db.example.com", "port": 5432, "database": "app",
           "user": "aurora_reader", "password": "s3cret", "sslmode": "require"}
    raw.update(overrides)
    return raw


def test_settings_are_cleaned_and_defaulted():
    settings = clean_settings(_settings(port="6432", name="", sslmode=None))
    assert settings["port"] == 6432
    assert settings["name"] == "app"
    assert settings["sslmode"] == pg.DEFAULT_SSL_MODE


@pytest.mark.parametrize("overrides", [
    {"host": ""},
    {"host": "/var/run/postgresql"},
    {"host": "user@db.example.com"},
    {"host": "db example com"},
    {"port": 0},
    {"port": "five"},
    # Digits to str.isdigit, not to int(): refused with the port sentence, not a crash.
    {"port": "\u00b2"},
    {"port": "\u0665\u0664\u0663\u0662"},
    {"port": True},
    {"database": ""},
    {"user": ""},
    {"password": ""},
    {"sslmode": "trust-me"},
])
def test_bad_settings_are_refused_with_a_sentence(overrides):
    with pytest.raises(PostgresError):
        clean_settings(_settings(**overrides))


def test_aurora_does_not_connect_to_itself(monkeypatch):
    for host in ("127.0.0.1", "169.254.169.254", "0.0.0.0"):
        with pytest.raises(PostgresError):
            pg._allowed_address(host, 5432)


def test_a_private_address_follows_the_install_setting(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", "true")
    assert pg._allowed_address("10.1.2.3", 5432) == "10.1.2.3"
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", "false")
    with pytest.raises(PostgresError):
        pg._allowed_address("10.1.2.3", 5432)


def test_a_refused_statement_never_reaches_a_connection(monkeypatch):
    def _no_connection(*_args, **_kwargs):
        raise AssertionError("connected for a statement that should have been refused")

    monkeypatch.setattr(pg, "_connect", _no_connection)
    with pytest.raises(PostgresError) as refused:
        pg.run_query(clean_settings(_settings()), "DELETE FROM deliveries")
    assert "only reads" in str(refused.value)


def test_a_result_reads_as_one_value_or_one_line_per_row():
    assert pg.as_text({"rows": [[7]]}) == "7"
    assert pg.as_text({"rows": [[None]]}) == ""
    assert pg.as_text({"rows": []}) == ""
    assert pg.as_text({"rows": [["acme", 3], ["globex", None]]}) == "acme | 3\nglobex | "


def test_cells_are_made_plain_and_bounded():
    assert pg._cell(Decimal("12")) == 12
    assert pg._cell(Decimal("12.50")) == "12.50"
    assert pg._cell(datetime(2026, 11, 30, 4, 9, tzinfo=timezone.utc)) == "2026-11-30T04:09:00+00:00"
    assert pg._cell(b"abc") == "<3 bytes>"
    assert pg._cell({"b": 1, "a": 2}) == '{"a": 2, "b": 1}'
    assert len(pg._cell("x" * 5000)) == pg.MAX_CELL_CHARS + 3


# ---- what the connect page may say ------------------------------------------------

def test_the_connect_page_gets_a_sentence_for_bad_settings_without_an_exception():
    settings, wrong = pg.read_settings(_settings(port=0))
    assert settings is None and wrong == "Port must be a number between 1 and 65535."
    settings, wrong = pg.read_settings(_settings())
    assert wrong == "" and settings["host"] == "db.example.com"


@pytest.mark.parametrize("driver_said, kind", [
    ('connection to server at "10.0.0.5", port 5432 failed: FATAL:  password authentication failed for user "x"', "auth"),
    ('FATAL:  no pg_hba.conf entry for host "10.0.0.9", user "x", database "app"', "auth"),
    ('FATAL:  database "nope" does not exist', "no_database"),
    ("server does not support SSL, but SSL was required", "ssl"),
    ('connection to server at "10.0.0.5", port 5432 failed: Connection refused', "unreachable"),
    ("timeout expired", "unreachable"),
])
def test_a_driver_error_is_sorted_into_a_kind(driver_said, kind):
    assert pg._connection_code(Exception(driver_said)) == kind


def test_the_connect_page_is_told_the_kind_of_problem_and_never_the_databases_words(monkeypatch):
    secret_words = 'connection to server at "10.0.0.5" failed: FATAL: password authentication failed for user "svc_internal"'

    def _refused(_settings):
        raise PostgresError("Could not reach the database: " + secret_words, "auth")

    monkeypatch.setattr(pg, "probe", _refused)
    found, kind = pg.try_probe(clean_settings(_settings()))
    assert found is None and kind == "auth"
    assert "svc_internal" not in pg.CONNECT_PROBLEMS[kind] and "10.0.0.5" not in pg.CONNECT_PROBLEMS[kind]

    def _crashed(_settings):
        raise RuntimeError("boom")

    monkeypatch.setattr(pg, "probe", _crashed)
    assert pg.try_probe(clean_settings(_settings())) == (None, "failed")
    # A kind the page has no words for falls back to the plain one.
    monkeypatch.setattr(pg, "probe", lambda _s: (_ for _ in ()).throw(PostgresError("x", "statement")))
    assert pg.try_probe(clean_settings(_settings())) == (None, "failed")


def test_a_number_that_is_not_one_is_shown_as_text():
    assert pg._cell(1.5) == 1.5
    assert pg._cell(float("nan")) == "nan"
    assert pg._cell(float("inf")) == "inf"


# ---- how much of a result ever reaches this process ------------------------------

class _Cursor:
    def __init__(self, rows):
        self.rows, self.ran, self.asked, self.description = rows, None, None, None

    def __enter__(self):
        return self

    def __exit__(self, *_failed):
        return False

    def execute(self, sql):
        self.ran = sql

    def fetchmany(self, count):
        from types import SimpleNamespace

        self.asked = count
        self.description = [SimpleNamespace(name="value")]
        return self.rows[:count]


class _Connection:
    def __init__(self, rows):
        self.cur, self.cursor_name = _Cursor(rows), None

    def cursor(self, name=None):
        self.cursor_name = name
        return self.cur

    def rollback(self):
        pass

    def close(self):
        pass


def _run(monkeypatch, rows, sql="SELECT value FROM things;", **limits):
    conn = _Connection(rows)
    monkeypatch.setattr(pg, "_connect", lambda *_a, **_k: conn)
    return conn, pg.run_query(clean_settings(_settings()), sql, **limits)


def test_the_database_keeps_the_rows_and_sends_only_as_many_as_are_shown(monkeypatch):
    conn, result = _run(monkeypatch, [[n] for n in range(100_000)], max_rows=5)
    # A named cursor is a server-side one: without it every row arrives first.
    assert conn.cursor_name
    assert conn.cur.asked == 6
    # It is declared around the statement, so the statement ends without a semicolon.
    assert conn.cur.ran == "SELECT value FROM things"
    assert result["rows"] == [[0], [1], [2], [3], [4]] and result["truncated"] is True
    assert result["columns"] == ["value"]


def test_one_row_wider_than_the_limit_is_refused_and_not_returned_whole(monkeypatch):
    wide = [["x" * pg.MAX_CELL_CHARS] * 100]
    with pytest.raises(PostgresError) as refused:
        _run(monkeypatch, wide)
    assert refused.value.code == "too_wide"
