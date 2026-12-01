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
