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
# Procedures that run SQL or a command passed to them as text, a statement prepared
# that way, or SQL kept to run later as a job. Compared in lower case. This list is
# best effort: the read-only login is what stops a change.
_RUNS_SQL_TEXT = (
    "sp_executesql", "sp_sqlexec", "sp_prepare", "sp_prepexec", "sp_execute", "sp_unprepare",
    "sp_cursoropen", "sp_cursorprepare", "sp_cursorprepexec", "sp_cursorexecute",
    "sp_msforeachdb", "sp_msforeachtable", "sp_msforeach_worker", "xp_cmdshell",
    "sp_execute_external_script", "sp_send_dbmail", "sp_add_jobstep", "sp_update_jobstep",
)
_RUNS_SQL_TEXT_PATTERN = "|".join(_RUNS_SQL_TEXT)
# SQL run from a string or a variable: EXEC(...), EXEC @variable (not EXEC @status =
# proc), and a call of one of the procedures above, with EXEC or as the first
# statement, where a call may leave EXEC out. A parameter could otherwise carry SQL
# nobody approved, and a literal could carry a COMMIT this check cannot see. Read on
# _code_only's text with quoted names kept, so [sp_executesql] is seen too.
_RUNS_BUILT_SQL = re.compile(
    r"\bexec(?:ute)?\s*\("
    r"|\bexec(?:ute)?\s+(?:@\w+\s*=\s*)?@\w+\b(?!\s*=)"
    r"|\bexec(?:ute)?\s+(?:@\w+\s*=\s*)?(?:\w*\s*\.\s*){0,3}(?:" + _RUNS_SQL_TEXT_PATTERN + r")\b"
)
_TOKEN = re.compile(r"\w+|\S")
_NOT_WORD = re.compile(r"\W")
# SQL Server ends a -- comment at either character, alone or as a pair.
_LINE_END = re.compile(r"[\r\n]")
_CLOSES = {"'": "'", '"': '"', "[": "]", "--": "\n", "/*": "*/"}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$")
MAX_DESCRIPTION = 500
MAX_SQL = 20_000
MAX_PARAMS = 10
_LOG = "[SQLServerQueries]"
_COLUMNS = "id, name, description, sql_text, params, updated_by, updated_at, databases"


class QueryNameTaken(Exception):
    pass


class InvalidInput(ValueError):
    """A form field to fix. ``message`` is written for the person filling in the form."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# A doubled closer inside a literal or a quoted name is an escaped one ('it''s', [a]]b]).
_ESCAPED_BY_DOUBLING = ("'", '"', "[")


def _code_only(sql: str, keep_names: bool = False) -> str:
    """The SQL with string literals and comments blanked out, so a word inside them
    is not taken for a statement. Quoted names are blanked too, or with keep_names
    written as the plain name they stand for, with each character that is not a
    letter, digit or underscore made an underscore, so [my-db] reads as one word.
    Reads forward only.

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
        end = _past(sql, opening, i)
        if keep_names and opening in ('"', "["):
            closer = _CLOSES[opening]
            kept.append(" " + _NOT_WORD.sub("_", sql[i + 1:end - 1].replace(closer * 2, closer)) + " ")
        else:
            kept.append(" ")
        i = end
    return "".join(kept)


def _past(sql: str, opening: str, start: int) -> int:
    """Where the literal, comment or quoted name opened at start ends."""
    if opening == "--":
        line_end = _LINE_END.search(sql, start + 2)
        return line_end.start() if line_end else len(sql)
    closer = _CLOSES[opening]
    end = sql.find(closer, start + len(opening))
    while end >= 0 and opening in _ESCAPED_BY_DOUBLING and sql.startswith(closer, end + 1):
        end = sql.find(closer, end + 2)
    if end < 0:
        raise InvalidInput("SQL: a string, quoted name or comment is not closed")
    if opening == "/*" and "/*" in sql[start + 2:end]:
        raise InvalidInput("SQL: an approved query cannot put a comment inside a comment")
    return end + len(closer)


def _first_call_runs_sql_text(named: str) -> bool:
    """Whether the first statement calls a procedure that runs SQL text. A first
    statement may call a procedure without EXEC (sys . sp_executesql @x)."""
    # Comments are blanked to spaces, so a long one ahead of the call is stripped here.
    tokens = _TOKEN.findall(named.lstrip(), 0, 400)
    i = 0
    # Past the qualifiers: "master", ".", ".", "sp_executesql".
    while i < len(tokens) - 1 and (tokens[i] == "." or tokens[i + 1] == "."):
        i += 1
    return bool(tokens) and tokens[i] in _RUNS_SQL_TEXT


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
    named = _code_only(lowered, keep_names=True)
    if _RUNS_BUILT_SQL.search(named) or _first_call_runs_sql_text(named):
        raise InvalidInput(
            "SQL: an approved query cannot run SQL or a command from a string or a variable (EXEC(...), "
            "EXEC @variable, sp_executesql, sp_MSforeachdb, xp_cmdshell). Approve the statement itself"
        )
    if _KEEPS_CHANGES.search(code):
        raise InvalidInput(
            "SQL: an approved query cannot COMMIT or change IMPLICIT_TRANSACTIONS or ANSI_DEFAULTS. "
            "Aurora rolls every run back, so nothing it changes is kept"
        )
    return {
        "name": name,
        "description": description.strip(),
        "sql": sql,
        "params": _params(payload.get("params")),
        "databases": _databases(payload.get("databases")),
    }


MAX_DATABASES = 50


def _databases(raw: Any) -> List[str]:
    """The ids of the databases this query may run on. None or empty: every one."""
    raw = raw or []
    if not isinstance(raw, list) or not all(isinstance(d, str) and d for d in raw) or len(raw) > MAX_DATABASES:
        raise InvalidInput(f"Databases must be a list of up to {MAX_DATABASES} database ids")
    return list(dict.fromkeys(raw))


def runs_on(query: Dict[str, Any], account_id: str) -> bool:
    return not query["databases"] or account_id in query["databases"]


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
    limited_to = row[7] if isinstance(row[7], list) else json.loads(row[7] or "[]")
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2] or "",
        "sql": row[3],
        "params": params,
        "updatedBy": row[5],
        "updatedAt": row[6].isoformat() if row[6] else None,
        "databases": limited_to,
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
        values = (
            fields["name"], fields["description"], fields["sql"], json.dumps(fields["params"]),
            json.dumps(fields["databases"]), user_id,
        )
        try:
            if query_id is None:
                cur.execute(
                    "INSERT INTO sqlserver_queries"
                    " (org_id, name, description, sql_text, params, databases, created_by, updated_by)"
                    " VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)"
                    f" RETURNING {_COLUMNS}",
                    (org_id, *values, user_id),
                )
            else:
                cur.execute(
                    "UPDATE sqlserver_queries SET name = %s, description = %s, sql_text = %s,"
                    " params = %s::jsonb, databases = %s::jsonb, updated_by = %s, updated_at = NOW()"
                    f" WHERE id = %s AND org_id = %s RETURNING {_COLUMNS}",
                    (*values, query_id, org_id),
                )
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            raise QueryNameTaken(fields["name"]) from None
        row = cur.fetchone()
        conn.commit()
        return _row(row) if row else None


def forget_databases(cur, org_id: str, removed) -> List[tuple]:
    """Take removed databases off the queries limited to them, in the caller's
    transaction. A query left with none is deleted: it was approved only for them,
    and with no database it would run on every one. Returns (deleted, query) pairs."""
    cur.execute(
        f"SELECT {_COLUMNS} FROM sqlserver_queries WHERE org_id = %s AND databases ?| %s",
        (org_id, list(removed)),
    )
    changed = []
    for query in [_row(r) for r in cur.fetchall()]:
        left = [d for d in query["databases"] if d not in removed]
        if left:
            cur.execute(
                "UPDATE sqlserver_queries SET databases = %s::jsonb WHERE id = %s AND org_id = %s",
                (json.dumps(left), query["id"], org_id),
            )
        else:
            cur.execute("DELETE FROM sqlserver_queries WHERE id = %s AND org_id = %s", (query["id"], org_id))
        changed.append((not left, {**query, "databases": left}))
    return changed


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
