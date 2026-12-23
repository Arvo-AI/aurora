"""The agent tool keeps a result inside the size its answer can hold."""

import json

from chat.backend.agent.tools import sqlserver_tool


def _body(columns, rows):
    return {"database": "orders-prod", "query": "q", "columns": columns, "rows": rows,
            "row_count": len(rows), "truncated": False}


def test_a_small_result_is_returned_whole():
    body = _body(["id"], [[1], [2]])
    assert json.loads(sqlserver_tool._fit(body)) == body


def test_rows_are_dropped_until_the_result_fits_and_it_says_so():
    rows = [["x" * 1000] for _ in range(200)]
    out = sqlserver_tool._fit(_body(["wide"], rows))
    assert len(out) <= sqlserver_tool.MAX_OUTPUT_CHARS
    fitted = json.loads(out)
    assert 0 < fitted["row_count"] < 200
    assert fitted["truncated"] is True
    assert "returned rows fit" in fitted["note"]


def test_a_cut_result_keeps_the_most_rows_that_fit_under_the_summary_limit():
    from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS

    # 500 rows of 6 ordinary columns: about 45,000 characters, over the limit.
    rows = [[i, "web-prod-07", "RUNNABLE", "2026-12-22T21:43:57", 1234.5, "SELECT * FROM orders"] for i in range(500)]
    body = _body(["id", "host", "status", "at", "cpu_ms", "text"], rows)
    out = sqlserver_tool._fit(body)
    assert len(out) < PASS_THROUGH_CHARS
    kept = json.loads(out)["row_count"]
    assert kept > 250
    assert len(sqlserver_tool._first_rows(body, kept + 1)) > sqlserver_tool.MAX_OUTPUT_CHARS
    assert "narrow the query's parameters" in json.loads(out)["note"]


def test_columns_alone_too_wide_still_fit():
    columns = ["c" * 128 + str(i) for i in range(600)]
    out = sqlserver_tool._fit(_body(columns, []))
    assert len(out) <= sqlserver_tool.MAX_OUTPUT_CHARS
    assert "too wide" in json.loads(out)["note"]


def test_a_refusal_that_grows_when_escaped_still_fits():
    # Each of these characters becomes six when written as JSON.
    out = sqlserver_tool._fit({"error": "\u4e00" * 11000, "code": "NOT_APPROVED"})
    assert len(out) <= sqlserver_tool.MAX_OUTPUT_CHARS
    assert json.loads(out)["code"] == "NOT_APPROVED"


def test_a_long_refusal_keeps_its_code():
    body = {"error": "x is not an approved query. Approved: " + ", ".join("q" * 80 for _ in range(1000)),
            "code": "NOT_APPROVED"}
    out = sqlserver_tool._fit(body)
    assert len(out) <= sqlserver_tool.MAX_OUTPUT_CHARS
    assert json.loads(out)["code"] == "NOT_APPROVED"


def test_a_number_is_accepted_as_a_parameter_value():
    from chat.backend.agent.tools.sqlserver_tool import SQLServerRunQueryArgs

    args = SQLServerRunQueryArgs(query="session", params={"session_id": 53})
    assert args.params == {"session_id": 53}
