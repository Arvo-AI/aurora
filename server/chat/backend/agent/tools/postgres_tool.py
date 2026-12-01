"""Read the PostgreSQL database an org connected.

The agent's side of connectors/postgres_connector/client.py, which holds the
rules: one SELECT, a read-only session, a time limit and a cap on rows. This
tool changes nothing, so it is available in Ask mode and to a background
investigation, and a monitor may run the same kind of query on a schedule
(services/detection/execution.py).
"""

import json
import logging
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from connectors.postgres_connector.client import (
    DEFAULT_MAX_ROWS,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_ROWS_CEILING,
    PROVIDER,
    PostgresError,
    as_text,
    run_query,
)

logger = logging.getLogger(__name__)

_NOT_CONNECTED = "No PostgreSQL database is connected."


class QueryPostgresArgs(BaseModel):
    sql: str = Field(description=(
        "One read-only query: a single SELECT, or WITH ... SELECT. Nothing else runs. Bound it: "
        "filter on a time column and aggregate (count, group by) rather than listing rows. To "
        "find your way around, query information_schema.tables and information_schema.columns "
        "(table_schema = 'public')."
    ))
    max_rows: int = Field(default=DEFAULT_MAX_ROWS, description=(
        "Most rows to return, up to %d. The result says when there were more." % MAX_ROWS_CEILING
    ))


def _settings(user_id: str) -> Optional[Dict[str, Any]]:
    from utils.auth.token_management import get_token_data

    try:
        settings = get_token_data(user_id, PROVIDER)
    except Exception:
        logger.exception("[PostgresTool] Could not read the stored connection")
        return None
    if not isinstance(settings, dict) or not settings.get("host") or not settings.get("password"):
        return None
    return settings


def is_postgres_connected(user_id: str) -> bool:
    return _settings(user_id) is not None


def query_postgres(sql: str, max_rows: int = DEFAULT_MAX_ROWS, user_id: Optional[str] = None,
                   **_kwargs) -> str:
    """Run one read-only query on the connected database and return its rows as JSON."""
    if not user_id:
        return json.dumps({"error": "User context not available"})
    settings = _settings(user_id)
    if settings is None:
        return json.dumps({"error": _NOT_CONNECTED})
    try:
        result = run_query(settings, sql, max_rows=max_rows)
    except PostgresError as refused:
        return json.dumps({"error": str(refused)})
    except Exception:
        logger.exception("[PostgresTool] Query failed unexpectedly")
        return json.dumps({"error": "The query could not be run."})
    answer = {
        "database": settings.get("name") or settings.get("database"),
        "columns": result["columns"],
        "rows": result["rows"],
        "row_count": len(result["rows"]),
        "elapsed_ms": result["elapsed_ms"],
    }
    if result["truncated"]:
        answer["note"] = "There were more rows than shown. Aggregate, or filter further."
    return json.dumps(answer, default=str)


def run_for_check(user_id: str, sql: str, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Run a monitor's query. Shaped like the other executors' results:
    {success, output} or {success: False, error, ...}.

    final_command and return_code are present only when the database itself
    answered with an error: that is a failed query, not lost access
    (execution._ran_and_failed).
    """
    settings = _settings(user_id)
    if settings is None:
        return {"success": False, "error": _NOT_CONNECTED}
    try:
        result = run_query(settings, sql, max_rows=MAX_ROWS_CEILING, timeout_seconds=timeout)
    except PostgresError as refused:
        failed = {"success": False, "error": str(refused)}
        if str(refused).startswith("The database refused the query"):
            failed.update(final_command=sql, return_code=1)
        return failed
    except Exception:
        logger.exception("[PostgresTool] A monitor's query failed unexpectedly")
        return {"success": False, "error": "The query could not be run."}
    if result["truncated"]:
        # A monitor judges what it is given. Part of a result judged as the whole
        # can read healthy when it is not: 500 of 1,500 rows are "under 1,000".
        return {
            "success": False, "final_command": sql, "return_code": 1,
            "error": "The query returned more than %d rows, so only part of the result was read. "
                     "Count or aggregate in the query so it returns one value." % MAX_ROWS_CEILING,
        }
    return {"success": True, "output": as_text(result), "final_command": sql, "return_code": 0}
