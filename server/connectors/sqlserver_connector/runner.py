"""Run one approved query, and record every attempt in the audit log.

The caller's role and team are checked here, on every run, not only when the
agent is offered the tool. Refused and failed runs are recorded as well as the
ones that return rows.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from connectors.sqlserver_connector import client, databases, queries
from utils.log_sanitizer import hash_for_log

logger = logging.getLogger(__name__)

AUDIT_ACTION = "sql_query_run"
SAVED_ACTION = "sql_query_saved"
DELETED_ACTION = "sql_query_deleted"
DATABASE_ADDED = "sql_database_added"
DATABASE_CHANGED = "sql_database_changed"
DATABASE_REMOVED = "sql_database_removed"
LOG_ACTIONS = (AUDIT_ACTION, SAVED_ACTION, DELETED_ACTION, DATABASE_ADDED, DATABASE_CHANGED, DATABASE_REMOVED)
# What ran, with which values, and where: shown to admins on the SQL Server page only.
# The general audit log, which every viewer can read, leaves these out.
PRIVATE_DETAIL = ("sql", "params", "error", "database", "databases", "host", "port", "login")
AUDIT_RESOURCE = "sqlserver_database"


def _audit(user_id: str, record: Optional[Dict[str, Any]], detail: Dict[str, Any]) -> None:
    from routes.audit_routes import record_audit_event
    from utils.auth.stateless_auth import get_org_id_for_user

    record_audit_event(
        get_org_id_for_user(user_id) or "",
        user_id,
        AUDIT_ACTION,
        AUDIT_RESOURCE,
        record["account_id"] if record else None,
        _storable(detail),
    )


def _slack_guest(user_id: str, session_id: Optional[str]) -> Dict[str, Any]:
    """Who asked, when it was not the account the chat runs as. A Slack sender with
    no Aurora account runs under the connector owner's id, pinned to a general viewer."""
    from utils.auth.connector_access import pinned_roles

    if pinned_roles() is None:
        return {}
    slack_user = _slack_sender(user_id, session_id) if session_id else None
    return {"slack_guest": True, **({"slack_user": slack_user} if slack_user else {})}


def _slack_sender(user_id: str, session_id: str) -> Optional[str]:
    """The Slack user id the chat was started for, from the session's metadata."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            if not set_rls_context(cur, conn, user_id, log_prefix="[SQLServer]"):
                return None
            cur.execute(
                "SELECT ui_state->'triggerMetadata'->>'slack_user_id' FROM chat_sessions WHERE id = %s",
                (session_id,),
            )
            row = cur.fetchone()
    except Exception:
        logger.warning("[SQLServer] Could not read the Slack sender of a guest's run")
        return None
    return row[0] if row and row[0] else None


def _refused(user_id: str, record, detail: Dict[str, Any], code: str, message: str) -> Dict[str, Any]:
    _audit(user_id, record, {**detail, "outcome": "refused", "code": code, "error": message})
    return {"error": message, "code": code}


def _storable(value: Any) -> Any:
    """The detail as Postgres can store it in jsonb: a lone surrogate or a NUL, which
    the agent can send in any argument, is written out instead of failing the insert."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8").replace("\x00", "\\x00")
    if isinstance(value, dict):
        return {_storable(str(key)): _storable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_storable(item) for item in value]
    return value


def _check_params(query: Dict[str, Any], given: Dict[str, Any]) -> tuple:
    """(values by declared name, error). Names match ignoring case and a leading @."""
    by_lower = {}
    for key, value in (given or {}).items():
        by_lower[str(key).lstrip("@").lower()] = value
    values = {}
    for name in query["params"]:
        if name.lower() not in by_lower:
            return None, f"Missing parameter {name}. This query takes: {', '.join(query['params'])}"
        value = by_lower.pop(name.lower())
        if value is None:
            return None, f"Parameter {name} has no value"
        text = value if isinstance(value, str) else str(value)
        # nvarchar counts UTF-16 code units: a character outside the BMP takes two.
        # surrogatepass: a lone surrogate still counts, rather than raising here.
        if len(text.encode("utf-16-le", "surrogatepass")) // 2 > client.MAX_PARAM_CHARS:
            return None, f"Parameter {name} is longer than {client.MAX_PARAM_CHARS} characters"
        values[name] = text
    if by_lower:
        takes = ", ".join(query["params"]) or "no parameters"
        return None, f"Unknown parameter {', '.join(sorted(by_lower))}. This query takes {takes}"
    return values, None


def _execute(record: Dict[str, Any], sql: str, values: Dict[str, str]) -> tuple:
    """(result, None), or (None, SQLServerError). Never raises, so every run reaches the log."""
    try:
        conn = client.connect(client.Target.from_record(record), record["timeout_seconds"])
        try:
            right = client.write_right(conn)
            if right:
                return None, client.SQLServerError("login_can_write", client.write_login_message(right))
            return client.run(conn, sql, values, record["row_limit"]), None
        finally:
            conn.close()
    except client.SQLServerError as exc:
        return None, exc
    except Exception:
        logger.exception("[SQLServer] Unexpected failure running an approved query")
        return None, client.SQLServerError("error", "The query could not be run")


def _approved(user_id: str, query_name: str, record: Dict[str, Any]) -> tuple:
    """(the approved query, None), or (None, why it cannot run on this database)."""
    query = queries.get_query(user_id, query_name)
    if query is not None and queries.runs_on(query, record["account_id"]):
        return query, None
    names = ", ".join(
        q["name"] for q in queries.list_queries(user_id) if queries.runs_on(q, record["account_id"])
    ) or "none"
    where = databases.display_name(record)
    if query is not None:
        return None, f"{query['name']} is not approved for {where}. Approved for {where}: {names}"
    return None, f"{query_name} is not an approved query. Only approved queries run. Approved for {where}: {names}"


def run_approved_query(
    user_id: str,
    query_name: str,
    database: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    detail: Dict[str, Any] = {"query": query_name, "params": params or {}, **_slack_guest(user_id, session_id)}
    if session_id:
        detail["session_id"] = session_id

    records = databases.list_databases(user_id)
    try:
        record = databases.resolve(user_id, records, database)
    except databases.DatabaseAccessError as exc:
        detail["database"] = database
        return _refused(user_id, None, detail, exc.code, exc.message)
    detail["database"] = databases.display_name(record)

    try:
        query, refusal = _approved(user_id, query_name, record)
    except Exception:
        logger.exception("[SQLServer] Could not read the approved queries")
        message = "Could not read the approved queries. Try again in a moment."
        _audit(user_id, record, {**detail, "outcome": "error", "error": message})
        return {"error": message, "code": "ERROR"}
    if refusal:
        return _refused(user_id, record, detail, "NOT_APPROVED", refusal)
    detail["query"] = query["name"]
    detail["sql"] = query["sql"]

    values, problem = _check_params(query, params or {})
    if problem:
        return _refused(user_id, record, detail, "BAD_PARAMS", problem)

    started = time.monotonic()
    result, exc = _execute(record, query["sql"], values)
    if exc is not None and exc.kind == "login_can_write":
        return _refused(user_id, record, detail, "LOGIN_CAN_WRITE", exc.message)
    if exc is not None:
        duration_ms = int((time.monotonic() - started) * 1000)
        outcome = "timeout" if exc.kind == "timeout" else "error"
        _audit(user_id, record, {**detail, "outcome": outcome, "error": exc.message, "duration_ms": duration_ms})
        logger.info("[SQLServer] Run of an approved query ended in %s for user %s", outcome, hash_for_log(user_id))
        message = exc.message
        if exc.kind == "timeout":
            message = f"Stopped at the {record['timeout_seconds']}s timeout set for {databases.display_name(record)}"
        return {"error": message, "code": outcome.upper(), "database": databases.display_name(record)}

    duration_ms = int((time.monotonic() - started) * 1000)
    _audit(user_id, record, {
        **detail,
        "outcome": "ok",
        "rows": result["row_count"],
        "truncated": result["truncated"],
        "duration_ms": duration_ms,
    })
    body = {
        "database": databases.display_name(record),
        "query": query["name"],
        **result,
        "duration_ms": duration_ms,
    }
    if result["truncated"]:
        body["note"] = (
            f"Only the first {record['row_limit']} rows, the limit set for this database. "
            "More rows matched. Say so when showing these."
        )
    return body


def catalog(user_id: str) -> Dict[str, Any]:
    """The databases this caller may use and the approved queries that run on them, for the agent."""
    records = [r for r in databases.list_databases(user_id) if databases.allowed(user_id, r["account_id"])]
    if not records:
        return {"error": "No SQL Server database is connected that you may use", "code": "NOT_CONNECTED"}
    names = {r["account_id"]: databases.display_name(r) for r in records}
    listed = []
    for q in queries.list_queries(user_id):
        usable = [names[d] for d in q["databases"] if d in names]
        if q["databases"] and not usable:
            continue
        entry = {"name": q["name"], "description": q["description"], "params": q["params"]}
        if q["databases"]:
            entry["only_on"] = usable
        listed.append(entry)
    return {
        "databases": [
            {"database": names[r["account_id"]], "id": r["account_id"],
             "timeout_seconds": r["timeout_seconds"], "row_limit": r["row_limit"]}
            for r in records
        ],
        "queries": listed,
    }
