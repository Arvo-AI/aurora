"""Approved queries: the only SQL Aurora runs against SQL Server.

An admin saves each one with a name. The agent runs one by name and supplies
only parameter values, never SQL text.

Routes pass the org their request was authorized for (``org_id``); without it the
org comes from the user's record, which is what a chat run has.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from connectors.sqlserver_connector.client import PARAM_NAME
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool

# What ends or disables the transaction each run is rolled back in. ANSI_DEFAULTS
# OFF turns implicit transactions off too.
_KEEPS_CHANGES = re.compile(r"\b(?:commit|implicit_transactions|ansi_defaults)\b")
# SQL built at run time: EXEC(...) with anything but one literal, EXEC @variable
# (not EXEC @status = proc), and sp_executesql given anything but a literal. A
# parameter could otherwise carry SQL nobody approved. Read on _code_only's text,
# where each literal is ''.
_RUNS_BUILT_SQL = re.compile(
    r"\bexec(?:ute)?\s*\((?!\s*n?''\s*\))"
    r"|\bexec(?:ute)?\s+@\w+\b(?!\s*=)"
    r"|\bsp_(?:executesql|sqlexec)\b(?!\s+n?''(?!\s*\+))"
)
_CLOSES = {"'": "'", '"': '"', "[": "]", "--": "\n", "/*": "*/"}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$")
MAX_DESCRIPTION = 500
MAX_SQL = 20_000
MAX_PARAMS = 10
_LOG = "[SQLServerQueries]"
_COLUMNS = "id, name, description, sql_text, params, updated_by, updated_at"


class QueryNameTaken(Exception):
    pass


class InvalidInput(ValueError):
    """A form field to fix. ``message`` is written for the person filling in the form."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# A doubled closer inside a literal or a quoted name is an escaped one ('it''s', [a]]b]).
_ESCAPED_BY_DOUBLING = ("'", '"', "[")


def _code_only(sql: str) -> str:
    """The SQL with each string literal turned into '' and comments and quoted names
    blanked out, so a word inside them is not taken for a statement. Reads forward only.

    It reads them as SQL Server does, and refuses what it would have to guess at:
    one left open, or a comment inside a comment (SQL Server nests them)."""
    kept = []
    i = 0
    while i < len(sql):
        opening = sql[i:i + 2] if sql[i:i + 2] in _CLOSES else sql[i]
        if opening not in _CLOSES:
            kept.append(sql[i])
            i += 1
            continue
        i = _past(sql, opening, i)
        kept.append("''" if opening == "'" else " ")
    return "".join(kept)


def _past(sql: str, opening: str, start: int) -> int:
    """Where the literal, comment or quoted name opened at start ends."""
    closer = _CLOSES[opening]
    end = sql.find(closer, start + len(opening))
    if opening == "--":
        return len(sql) if end < 0 else end
    while end >= 0 and opening in _ESCAPED_BY_DOUBLING and sql.startswith(closer, end + 1):
        end = sql.find(closer, end + 2)
    if end < 0:
        raise InvalidInput("SQL: a string, quoted name or comment is not closed")
    if opening == "/*" and "/*" in sql[start + 2:end]:
        raise InvalidInput("SQL: an approved query cannot put a comment inside a comment")
    return end + len(closer)


def clean(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The fields of a query from the editor. Raises InvalidInput with what to fix."""
    name = payload.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not NAME.match(name):
        raise InvalidInput("Name: up to 80 letters, digits, spaces, dots, dashes or underscores")
    description = payload.get("description") or ""
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
        raise InvalidInput(f"Description: up to {MAX_DESCRIPTION} characters")
    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise InvalidInput("SQL is required")
    if len(sql) > MAX_SQL:
        raise InvalidInput(f"SQL: up to {MAX_SQL} characters")
    # The compile check runs a query under SET NOEXEC ON. SQL that switches it off
    # would run, unapproved, while it is being checked. Any spelling contains the word.
    lowered = sql.lower()
    if "noexec" in lowered:
        raise InvalidInput("SQL: an approved query cannot change NOEXEC")
    # Each run is rolled back so that it keeps no change. This catches the plain ways
    # of keeping one; SQL built as a string can still do it, which is why the page
    # asks for a read-only login.
    code = _code_only(lowered)
    if _RUNS_BUILT_SQL.search(code):
        raise InvalidInput(
            "SQL: an approved query cannot run SQL built at run time (EXEC(...), EXEC @variable, "
            "sp_executesql with a variable). Approve the statement itself"
        )
    if _KEEPS_CHANGES.search(code):
        raise InvalidInput(
            "SQL: an approved query cannot COMMIT or change IMPLICIT_TRANSACTIONS or ANSI_DEFAULTS. "
            "Aurora rolls every run back, so nothing it changes is kept"
        )
    return {"name": name, "description": description.strip(), "sql": sql, "params": _params(payload.get("params"))}


def _params(raw_params: Any) -> List[str]:
    """Declared parameter names, without a leading @."""
    raw_params = raw_params or []
    if not isinstance(raw_params, list) or not all(isinstance(p, str) for p in raw_params):
        raise InvalidInput("Parameters must be a list of names")
    params: List[str] = []
    seen = set()
    for raw in raw_params:
        param = raw.strip().lstrip("@")
        if not param:
            continue
        if len(params) == MAX_PARAMS:
            raise InvalidInput(f"Up to {MAX_PARAMS} parameters")
        if not PARAM_NAME.match(param):
            raise InvalidInput(f"Parameter {raw}: letters, digits and underscores, not starting with a digit")
        if param.lower() in seen:
            raise InvalidInput(f"Parameter {param} is listed twice")
        seen.add(param.lower())
        params.append(param)
    return params


def _row(row) -> Dict[str, Any]:
    params = row[4] if isinstance(row[4], list) else json.loads(row[4] or "[]")
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2] or "",
        "sql": row[3],
        "params": params,
        "updatedBy": row[5],
        "updatedAt": row[6].isoformat() if row[6] else None,
    }


def list_queries(user_id: str, org_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG)
        if not org_id:
            return []
        cur.execute(
            f"SELECT {_COLUMNS} FROM sqlserver_queries WHERE org_id = %s ORDER BY lower(name)",
            (org_id,),
        )
        return [_row(r) for r in cur.fetchall()]


def get_query(user_id: str, name: str, org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG)
        if not org_id:
            return None
        cur.execute(
            f"SELECT {_COLUMNS} FROM sqlserver_queries WHERE org_id = %s AND lower(name) = lower(%s)",
            (org_id, (name or "").strip()),
        )
        row = cur.fetchone()
        return _row(row) if row else None


def save_query(
    user_id: str, query_id: Optional[int], fields: Dict[str, Any], org_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Insert, or update query_id. None when query_id is not this org's."""
    import psycopg2

    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG)
        if not org_id:
            return None
        values = (fields["name"], fields["description"], fields["sql"], json.dumps(fields["params"]), user_id)
        try:
            if query_id is None:
                cur.execute(
                    "INSERT INTO sqlserver_queries"
                    " (org_id, name, description, sql_text, params, created_by, updated_by)"
                    " VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)"
                    f" RETURNING {_COLUMNS}",
                    (org_id, *values, user_id),
                )
            else:
                cur.execute(
                    "UPDATE sqlserver_queries SET name = %s, description = %s, sql_text = %s,"
                    " params = %s::jsonb, updated_by = %s, updated_at = NOW()"
                    f" WHERE id = %s AND org_id = %s RETURNING {_COLUMNS}",
                    (*values, query_id, org_id),
                )
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            raise QueryNameTaken(fields["name"]) from None
        row = cur.fetchone()
        conn.commit()
        return _row(row) if row else None


def delete_query(user_id: str, query_id: int, org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The deleted query, or None when it is not this org's."""
    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG)
        if not org_id:
            return None
        cur.execute(
            f"DELETE FROM sqlserver_queries WHERE id = %s AND org_id = %s RETURNING {_COLUMNS}",
            (query_id, org_id),
        )
        row = cur.fetchone()
        conn.commit()
        return _row(row) if row else None
