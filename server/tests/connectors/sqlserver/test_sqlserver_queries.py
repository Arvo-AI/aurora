"""What the approved-query editor accepts."""

import pytest

from connectors.sqlserver_connector import queries


def test_a_column_named_like_commit_is_not_refused():
    assert queries.clean({"name": "ok", "sql": "SELECT committed_at FROM t"})["sql"] == "SELECT committed_at FROM t"


def test_a_query_is_cleaned_and_its_parameters_lose_the_at_sign():
    fields = queries.clean({"name": " blocking-sessions ", "description": " Who blocks ", "sql": "SELECT 1",
                            "params": ["@session_id", " min_wait ", ""]})
    assert fields == {"name": "blocking-sessions", "description": "Who blocks", "sql": "SELECT 1",
                      "params": ["session_id", "min_wait"]}


@pytest.mark.parametrize("payload, fragment", [
    ({"name": "", "sql": "SELECT 1"}, "Name"),
    ({"name": "x;drop", "sql": "SELECT 1"}, "Name"),
    ({"name": "ok", "sql": "   "}, "SQL is required"),
    ({"name": "ok", "sql": "SELECT 1", "params": ["1st"]}, "Parameter 1st"),
    ({"name": "ok", "sql": "SELECT 1", "params": ["id", "ID"]}, "listed twice"),
    ({"name": "ok", "sql": "SELECT 1", "params": "id"}, "list of names"),
    ({"name": "ok", "sql": "SELECT 1", "params": [f"p{i}" for i in range(11)]}, "Up to 10"),
    # Refused at the eleventh name, before the rest are looked at.
    ({"name": "ok", "sql": "SELECT 1", "params": [f"p{i}" for i in range(10)] + ["1st"] * 20_000}, "Up to 10"),
    # The compile check relies on NOEXEC staying on.
    ({"name": "ok", "sql": "SET NOEXEC OFF; DELETE FROM orders"}, "NOEXEC"),
    ({"name": "ok", "sql": "set /**/ NoExec off; select 1"}, "NOEXEC"),
    # Each run is rolled back; these would keep a change.
    ({"name": "ok", "sql": "UPDATE t SET x = 1; COMMIT"}, "cannot COMMIT"),
    ({"name": "ok", "sql": "SET IMPLICIT_TRANSACTIONS OFF; DELETE FROM t"}, "cannot COMMIT"),
])
def test_bad_fields_say_what_to_fix(payload, fragment):
    with pytest.raises(queries.InvalidInput) as raised:
        queries.clean(payload)
    assert fragment in raised.value.message
