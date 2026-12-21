"""The general audit log leaves out what a SQL Server query ran and with which values."""

from routes.audit_routes import _hide_private_detail


def test_a_run_keeps_its_outcome_but_not_its_sql_or_values():
    row = {"action": "sql_query_run", "detail": {
        "query": "order-by-id", "database": "orders-prod", "outcome": "error", "rows": 0,
        "sql": "SELECT * FROM orders WHERE id = @id", "params": {"id": "42"}, "error": "Conversion failed for '42x'",
    }}
    _hide_private_detail(row)
    assert row["detail"] == {"query": "order-by-id", "database": "orders-prod", "outcome": "error", "rows": 0}


def test_other_events_are_left_alone():
    row = {"action": "connector_connected", "detail": {"sql": "kept", "params": {"a": 1}}}
    _hide_private_detail(row)
    assert row["detail"] == {"sql": "kept", "params": {"a": 1}}
