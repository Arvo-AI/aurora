"""SQL Server tools: list the approved queries, and run one by name.

There is deliberately no tool that takes SQL text. The agent picks an approved
query and supplies its parameter values; the server does the rest.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from connectors.sqlserver_connector import databases, runner

logger = logging.getLogger(__name__)

# Rows past this are left out of the answer, so one wide result cannot crowd the context.
MAX_OUTPUT_CHARS = 60_000


def is_sqlserver_connected(user_id: str) -> bool:
    """True when this user may run approved queries on at least one database."""
    return any(databases.allowed(user_id, r["account_id"]) for r in databases.list_databases(user_id))


def _too_wide(body: Dict[str, Any]) -> str:
    return json.dumps({
        "database": body.get("database"), "query": body.get("query"), "rows": [], "row_count": 0, "truncated": True,
        "note": "The result was too wide to show. Ask an admin for a query that returns fewer columns.",
    }, default=str)


def _fit(body: Dict[str, Any]) -> str:
    text = json.dumps(body, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    if "error" in body:
        # A refusal keeps its code: the agent decides what to do next by it.
        # Measured as serialized, since escaping can make the JSON longer than the text.
        error = str(body["error"])
        while len(text) > MAX_OUTPUT_CHARS:
            error = error[: len(error) // 2]
            text = json.dumps({**body, "error": error + " …"}, default=str)
        return text
    rows = body.get("rows")
    if not rows:
        return _too_wide(body)
    keep = len(rows)
    while keep > 0:
        keep = keep // 2 if keep > 8 else keep - 1
        trimmed = {
            **body,
            "rows": rows[:keep],
            "row_count": keep,
            "truncated": True,
            "note": f"Only the first {keep} of {len(rows)} returned rows fit in this answer. Say so when showing them.",
        }
        text = json.dumps(trimmed, default=str)
        if len(text) <= MAX_OUTPUT_CHARS:
            return text
    return _too_wide(body)


class SQLServerListQueriesArgs(BaseModel):
    pass


class SQLServerRunQueryArgs(BaseModel):
    query: str = Field(description="Name of an approved query, exactly as sqlserver_list_queries lists it.")
    database: Optional[str] = Field(
        default=None,
        description="Database name or id from sqlserver_list_queries. Required when more than one is listed.",
    )
    params: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Values for the query's parameters, by name, for example {\"session_id\": 53}. Each is sent as text.",
    )


def sqlserver_list_queries(*, user_id: Optional[str] = None, **kwargs: Any) -> str:
    """The databases this user may query and every approved query. Makes no call to SQL Server."""
    if not user_id:
        return json.dumps({"error": "User context not available"})
    return json.dumps(runner.catalog(user_id), default=str)


def sqlserver_run_query(
    query: str,
    database: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    *,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    **kwargs: Any,
) -> str:
    if not user_id:
        return json.dumps({"error": "User context not available"})
    try:
        body = runner.run_approved_query(user_id, query, database, params, session_id=session_id)
    except Exception:
        logger.exception("[SQLServer] Approved query run failed")
        return json.dumps({"error": "The query could not be run"})
    return _fit(body)
