"""SQL Server connector: databases, and the approved queries that may run on them.

Blueprint: sqlserver_bp
Prefix: /sqlserver
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from flask import Blueprint, jsonify, request

from chat.backend.agent.tools.mcp_tools import clear_credentials_cache
from connectors.sqlserver_connector import client, databases, queries, runner
from routes.audit_routes import record_audit_event
from utils.auth.connector_access import forget_scopes
from utils.auth.enforcer import enforce_with_reload
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import hash_for_log
from utils.secrets.secret_ref_utils import delete_user_secret

logger = logging.getLogger(__name__)

sqlserver_bp = Blueprint("sqlserver", __name__)

_CHANGED = "This database was registered again since the page loaded. Reload and check it before removing it."
_CHANGED_WHILE_CHECKING = (
    "Someone else changed this database while Aurora checked the login. Reload, check their change, and save again."
)
_BUSY = "Another change to SQL Server databases is in progress. Try again in a moment."
_NOT_GRANTED = "Your role or team was not granted SQL Server. Ask an admin to change it on the Access tab."
_ADMIN_REMOVES = (
    "Removing this database would also remove its Access rules or the approved queries limited to it, "
    "which only an admin can change. Ask an admin to remove it."
)
_NO_SUCH_QUERY = "No such query"
_LOAD_FAILED = "Failed to load SQL Server databases"


def _denied():
    return jsonify({"error": _NOT_GRANTED, "code": "CONNECTOR_DENIED"}), 403


def _text(payload: Dict[str, Any], key: str, label: str, limit: int = 256) -> str:
    value = payload.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if not value or len(value) > limit or any(ord(ch) < 32 for ch in value):
        raise queries.InvalidInput(f"{label} is required")
    return value


def _incoming(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The form's fields, checked. The password may be blank when updating a database."""
    host = _text(payload, "host", "Host")
    if not client.valid_host(host):
        raise queries.InvalidInput("Host: a host name or IP address, with no port or instance name")
    try:
        port = databases.clamp(payload.get("port"), 1433, 1, 65535)
        timeout = databases.clamp(
            payload.get("timeoutSeconds"), databases.DEFAULT_TIMEOUT_SECONDS, 1, databases.MAX_TIMEOUT_SECONDS,
        )
        row_limit = databases.clamp(payload.get("rowLimit"), databases.DEFAULT_ROW_LIMIT, 1, databases.MAX_ROW_LIMIT)
    except (TypeError, ValueError):
        raise queries.InvalidInput(
            f"Port 1-65535, timeout 1-{databases.MAX_TIMEOUT_SECONDS} seconds, "
            f"row limit 1-{databases.MAX_ROW_LIMIT}"
        ) from None
    password = payload.get("password")
    # Not stripped: spaces can be part of a password.
    if password is not None and (not isinstance(password, str) or len(password) > 500):
        raise queries.InvalidInput("Password is invalid")
    name = payload.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if len(name) > databases.MAX_NAME_LENGTH or any(ord(ch) < 32 for ch in name):
        raise queries.InvalidInput("Name is invalid")
    return {
        "name": name or None,
        "host": host,
        "port": port,
        "database": _text(payload, "database", "Database", 128),
        "username": _text(payload, "username", "Login", 128),
        "password": password or "",
        "trust_server_certificate": bool(payload.get("trustServerCertificate")),
        "timeout_seconds": timeout,
        "row_limit": row_limit,
    }


def _listing(user_id: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    items = []
    for index, record in enumerate(records):
        if databases.allowed(user_id, record["account_id"]):
            items.append({**databases.summary(record), "allowed": True})
        else:
            # Enough to know it exists, nothing about where it is: the account id
            # is host:port/database, so it is replaced by a key for the list.
            items.append({
                "accountId": f"not-granted-{index}",
                "displayName": record.get("name") or "A database your team was not granted",
                "allowed": False,
            })
    return {"connected": bool(records), "databases": items}


@sqlserver_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    return jsonify(_listing(user_id, databases.list_databases(user_id)))


@sqlserver_bp.route("/connect", methods=["POST"])
@require_permission("connectors", "write")
def connect(user_id):
    """Add a database, or update one with the same host, port and database name."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    try:
        incoming = _incoming(payload)
    except queries.InvalidInput as exc:
        return jsonify({"error": exc.message}), 400
    account_id = databases.account_id_for(incoming["host"], incoming["port"], incoming["database"])

    # The login is checked before the lock is taken: an unreachable host can take
    # longer than the lock lasts. What it was checked against is compared again under it.
    existing, failure = _load_for_change(user_id)
    if failure:
        return failure
    current = _registered(existing, account_id)
    failure = _change_problem(user_id, existing, current, incoming, account_id)
    if failure:
        return failure
    facts, failure = _checked_login(user_id, incoming, account_id)
    if failure:
        return failure
    try:
        with databases.databases_lock(user_id):
            failure, record = _store_database(user_id, incoming, account_id, current, facts)
    except databases.DatabasesBusyError:
        return jsonify({"error": _BUSY}), 409
    if failure:
        return failure

    _audit_database(user_id, runner.DATABASE_CHANGED if current else runner.DATABASE_ADDED, record)
    clear_credentials_cache(user_id)
    body = _listing(user_id, databases.list_databases(user_id))
    body.update({"success": True, "replaced": current is not None, "accountId": account_id})
    return jsonify(body)


def _load_for_change(user_id: str):
    """(records, None), or (None, error response) when Vault cannot be read: never taken for 'none yet'."""
    try:
        return databases.list_databases(user_id, raise_on_error=True), None
    except Exception:
        logger.exception("[SQLServer] Failed to load databases for user %s", hash_for_log(user_id))
        return None, (jsonify({"error": _LOAD_FAILED}), 500)


def _name_taken(existing: List[Dict[str, Any]], name: Optional[str], account_id: str) -> bool:
    wanted = (name or "").lower()
    return bool(wanted) and any(
        (r.get("name") or "").lower() == wanted and r["account_id"] != account_id for r in existing
    )


def _registered(records: List[Dict[str, Any]], account_id: str) -> Optional[Dict[str, Any]]:
    return next((r for r in records if r["account_id"] == account_id), None)


def _change_problem(user_id: str, existing, current, incoming: Dict[str, Any], account_id: str):
    """An error response when this caller may not save this database as given, or None.
    A blank password keeps the saved one."""
    # Updating a database is managing it: the caller must be granted it.
    if current is not None and not databases.allowed(user_id, account_id):
        return _denied()
    if not incoming["password"]:
        if current is None:
            return jsonify({"error": "Password is required"}), 400
        incoming["password"] = current["password"]
    if _name_taken(existing, incoming["name"], account_id):
        return jsonify({"error": "Another database already uses that name"}), 409
    return None


def _checked_login(user_id: str, incoming: Dict[str, Any], account_id: str):
    """(what the server says about itself, None), or (None, error response)."""
    try:
        facts = client.probe(client.Target.from_record({**incoming, "account_id": account_id}))
    except client.SQLServerError as exc:
        logger.info("[SQLServer] Connect check failed (%s) for user %s", exc.kind, hash_for_log(user_id))
        return None, (jsonify({"error": exc.message}), 400)
    if facts["write_right"]:
        return None, (jsonify({"error": client.write_login_message(facts["write_right"])}), 400)
    return {"version": facts["version"], "edition": facts["edition"]}, None


def _store_database(user_id: str, incoming: Dict[str, Any], account_id: str, checked, facts: Dict[str, Any]):
    """(error response or None, the stored record). Runs under the lock.

    checked is the registration the login was checked against. If someone changed
    it meanwhile, this save would undo their change without anyone seeing it."""
    existing, failure = _load_for_change(user_id)
    if failure:
        return failure, None
    current = _registered(existing, account_id)
    if (current or {}).get("validated_at") != (checked or {}).get("validated_at"):
        return (jsonify({"error": _CHANGED_WHILE_CHECKING}), 409), None
    failure = _change_problem(user_id, existing, current, incoming, account_id)
    if failure:
        return failure, None

    record = {
        **incoming,
        "account_id": account_id,
        "name": incoming["name"] or (current or {}).get("name"),
        **facts,
        "validated_at": datetime.now(timezone.utc).isoformat(),
    }
    records = [record if r["account_id"] == account_id else r for r in existing]
    if current is None:
        records.append(record)
    try:
        databases.store_databases(user_id, records)
    except Exception:
        logger.exception("[SQLServer] Failed to store databases for user %s", hash_for_log(user_id))
        return (jsonify({"error": "Failed to store the SQL Server login"}), 500), None
    return None, record


def _audit_database(user_id: str, action: str, record: Dict[str, Any]) -> None:
    """Which database, where, and which login Aurora uses. Never the password."""
    record_audit_event(
        get_org_id_from_request() or "", user_id, action, runner.AUDIT_RESOURCE, record["account_id"],
        {
            "database": databases.display_name(record),
            "host": record.get("host"),
            "port": record.get("port"),
            "login": record.get("username"),
            "trust_server_certificate": bool(record.get("trust_server_certificate")),
            "timeout_seconds": record.get("timeout_seconds"),
            "row_limit": record.get("row_limit"),
        },
        request,
    )


@sqlserver_bp.route("/disconnect", methods=["DELETE"])
@require_permission("connectors", "write")
def disconnect(user_id):
    """Remove one database (?account=id), or every database the caller was granted.

    ?validated= is when the page saw it registered: a retry made after someone else
    registered it again is refused, rather than removing the newer registration."""
    selector = request.args.get("account")
    expected = request.args.get("validated")
    if selector is not None and not selector.strip():
        return jsonify({"error": "Name a database, or leave the selector out to remove all of yours"}), 400
    try:
        with databases.databases_lock(user_id):
            failure, remaining = _remove_databases(user_id, selector, expected)
        if failure:
            return failure
    except databases.DatabasesBusyError:
        return jsonify({"error": _BUSY}), 409
    except Exception:
        logger.exception("[SQLServer] Failed to disconnect for user %s", hash_for_log(user_id))
        return jsonify({"error": "Failed to disconnect SQL Server"}), 500
    clear_credentials_cache(user_id)
    body = _listing(user_id, remaining)
    body["success"] = True
    return jsonify(body)


def _removal(user_id: str, records: List[Dict[str, Any]], selector: Optional[str], expected: Optional[str] = None):
    """(account ids to remove, None), or (None, error response)."""
    granted = [r for r in records if databases.allowed(user_id, r["account_id"])]
    if not selector:
        if records and not granted:
            return None, _denied()
        return {r["account_id"] for r in granted}, None
    match = databases.find(records, selector)
    if match is None:
        return None, (jsonify({"error": "No connected database has that id"}), 404)
    if match not in granted:
        return None, _denied()
    if expected is not None and match.get("validated_at") != expected:
        return None, (jsonify({"error": _CHANGED}), 409)
    return {match["account_id"]}, None


def _remove_databases(user_id: str, selector: Optional[str], expected: Optional[str] = None):
    """(error response or None, the databases left). Runs under the lock.

    A removed database takes its Access rules and its place in approved queries with
    it, so they do not apply again if the same database is added back. They are
    committed only once the list itself is saved."""
    records, failure = _load_for_change(user_id)
    if failure:
        return failure, []
    removed, failure = _removal(user_id, records, selector, expected)
    if failure:
        return failure, []
    remaining = [r for r in records if r["account_id"] not in removed]
    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix="[SQLServer]")
        changed = queries.forget_databases(cur, org_id, removed)
        rules = forget_scopes(cur, org_id, databases.PROVIDER, removed, user_id)
        # Access rules and approved queries are an admin's to change, however they go.
        if (changed or rules) and not enforce_with_reload(user_id, org_id, "admin", "access"):
            return (jsonify({"error": _ADMIN_REMOVES}), 403), []
        failure = _store_remaining(user_id, remaining)
        if failure:
            return failure, []
        conn.commit()
    for record in records:
        if record["account_id"] in removed:
            _audit_database(user_id, runner.DATABASE_REMOVED, record)
    for deleted, query in changed:
        _audit_query(user_id, org_id, runner.DELETED_ACTION if deleted else runner.SAVED_ACTION, query)
    return None, remaining


def _store_remaining(user_id: str, remaining: List[Dict[str, Any]]):
    if remaining:
        databases.store_databases(user_id, remaining)
        return None
    databases.retire_connections(user_id)
    vault_ok, rows = delete_user_secret(user_id, databases.PROVIDER)
    if not vault_ok and rows == 0:
        logger.error("[SQLServer] Disconnect failed for user %s", hash_for_log(user_id))
        return jsonify({"error": "Failed to disconnect SQL Server"}), 500
    return None


@sqlserver_bp.route("/queries", methods=["GET"])
@require_permission("connectors", "read")
def list_queries(user_id):
    if not databases.allowed(user_id):
        return _denied()
    granted = _granted_ids(user_id)
    listed = queries.list_queries(user_id, get_org_id_from_request())
    return jsonify({"queries": [_shown(q, granted) for q in listed if _visible(q, granted)]})


def _visible(query: Dict[str, Any], granted: set) -> bool:
    """A query limited to databases the caller was not granted is not theirs to see,
    as it is not theirs to run: its SQL describes those databases."""
    return not query["databases"] or any(d in granted for d in query["databases"])


def _stored_query(user_id: str, org_id: str, query_id: int) -> Optional[Dict[str, Any]]:
    return next((q for q in queries.list_queries(user_id, org_id) if q["id"] == query_id), None)


def _hidden_query(user_id: str, org_id: str, query_id: int, granted: set) -> bool:
    stored = _stored_query(user_id, org_id, query_id)
    return stored is not None and not _visible(stored, granted)


def _shown(query: Dict[str, Any], granted: set) -> Dict[str, Any]:
    """A database the caller was not granted is counted, not named: its id holds the host."""
    mine = [d for d in query["databases"] if d in granted]
    return {**query, "databases": mine, "otherDatabases": len(query["databases"]) - len(mine)}


def _granted_ids(user_id: str) -> set:
    return {r["account_id"] for r in databases.list_databases(user_id) if databases.allowed(user_id, r["account_id"])}


# Under the proxy's 45 s, so the answer reaches the person who is waiting for it.
_COMPILE_DEADLINE_SECONDS = 30


def _compile_problem(user_id: str, fields: Dict[str, Any]) -> Optional[str]:
    """Why this query cannot be saved, or None once it compiles on one of the caller's
    databases it may run on.

    One database is enough: a query written for one schema need not compile on another.
    So the first success ends the check, and the others are not waited for.
    """
    records = [
        r for r in databases.list_databases(user_id)
        if databases.allowed(user_id, r["account_id"]) and queries.runs_on(fields, r["account_id"])
    ]
    if not records:
        return "Connect a database first, so the query can be checked before it is saved"

    def check(record):
        try:
            return record, client.compile_error(client.Target.from_record(record), fields["sql"], fields["params"]), None
        except client.SQLServerError as exc:
            return record, None, exc.message

    pool = ThreadPoolExecutor(max_workers=min(4, len(records)))
    results = []
    try:
        for future in as_completed([pool.submit(check, r) for r in records], timeout=_COMPILE_DEADLINE_SECONDS):
            result = future.result()
            if result[1] is None and result[2] is None:
                return None
            results.append(result)
    except FuturesTimeout:
        logger.info("[SQLServer] Compile check ran out of time for user %s", hash_for_log(user_id))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return _compile_failure(results)


def _compile_failure(results: List[tuple]) -> str:
    """The message for a query that compiled nowhere, from (record, error, unreachable) results."""
    if not results:
        return "Could not check it: no database answered in time. Try again in a moment."
    compiled = [(r, e) for r, e, unreachable in results if unreachable is None]
    if compiled:
        record, error = compiled[0]
        return f"It does not compile on {databases.display_name(record)}: {error}"
    record, _e, unreachable = results[0]
    return f"Could not check it: {databases.display_name(record)} did not answer. {unreachable}"


def _limit_problem(user_id: str, org_id: str, query_id: Optional[int], fields: Dict[str, Any]) -> Optional[str]:
    """Why the databases chosen for this query cannot be saved, or None. Each must be
    one the caller was granted. A database they were not granted cannot be seen on
    their page, so a change keeps it as it was."""
    granted = _granted_ids(user_id)
    if any(d not in granted for d in fields["databases"]):
        return "Databases: pick only databases connected here that you were granted"
    if query_id is not None:
        stored = _stored_query(user_id, org_id, query_id)
        if stored is not None and not _visible(stored, granted):
            return _NO_SUCH_QUERY
        hidden = [d for d in (stored or {}).get("databases", []) if d not in granted]
        fields["databases"] = [*fields["databases"], *hidden]
    return None


def _audit_query(user_id: str, org_id: str, action: str, query: Dict[str, Any]) -> None:
    record_audit_event(
        org_id, user_id, action, "sqlserver_query", str(query["id"]),
        {"name": query["name"], "sql": query["sql"], "params": query["params"], "databases": query["databases"]},
        request,
    )


@sqlserver_bp.route("/queries", methods=["POST"])
@require_permission("admin", "access")
def save_query(user_id):
    """Add an approved query, or change one (``id`` in the body). Admins only. It must compile first."""
    if not databases.allowed(user_id):
        return _denied()
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No org context"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    query_id = payload.get("id")
    if query_id is not None and (not isinstance(query_id, int) or isinstance(query_id, bool)):
        return jsonify({"error": "id must be a number"}), 400
    try:
        fields = queries.clean(payload)
    except queries.InvalidInput as exc:
        return jsonify({"error": exc.message}), 400
    problem = _limit_problem(user_id, org_id, query_id, fields)
    if problem == _NO_SUCH_QUERY:
        return jsonify({"error": problem}), 404
    if problem:
        return jsonify({"error": problem}), 400
    problem = _compile_problem(user_id, fields)
    if problem:
        return jsonify({"error": problem, "code": "DOES_NOT_COMPILE"}), 400
    try:
        saved = queries.save_query(user_id, query_id, fields, org_id)
    except queries.QueryNameTaken:
        return jsonify({"error": "Another approved query already has that name"}), 409
    if saved is None:
        return jsonify({"error": _NO_SUCH_QUERY}), 404
    _audit_query(user_id, org_id, runner.SAVED_ACTION, saved)
    return jsonify({"query": _shown(saved, _granted_ids(user_id))})


@sqlserver_bp.route("/queries/<int:query_id>", methods=["DELETE"])
@require_permission("admin", "access")
def delete_query(user_id, query_id):
    """Remove an approved query. Admins only."""
    if not databases.allowed(user_id):
        return _denied()
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No org context"}), 400
    if _hidden_query(user_id, org_id, query_id, _granted_ids(user_id)):
        return jsonify({"error": _NO_SUCH_QUERY}), 404
    deleted = queries.delete_query(user_id, query_id, org_id)
    if deleted is None:
        return jsonify({"error": _NO_SUCH_QUERY}), 404
    _audit_query(user_id, org_id, runner.DELETED_ACTION, deleted)
    return jsonify({"success": True})


_LOG_LIMIT = 200


@sqlserver_bp.route("/runs", methods=["GET"])
@require_permission("admin", "access")
def query_log(user_id):
    """The latest runs and approved-query changes, with who did each, for admins."""
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"events": []})
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        # No RLS needed — audit_log is not RLS-protected; scoped by org_id here.
        cur.execute(
            "SELECT a.id, a.created_at, a.action, a.detail, COALESCE(u.email, a.user_id)"
            " FROM audit_log a LEFT JOIN users u ON u.id = a.user_id"
            " WHERE a.org_id = %s AND a.action = ANY(%s)"
            " ORDER BY a.created_at DESC LIMIT %s",
            (org_id, list(runner.LOG_ACTIONS), _LOG_LIMIT),
        )
        rows = cur.fetchall()
    events = []
    for event_id, created_at, action, detail, who in rows:
        detail = detail if isinstance(detail, dict) else {}
        events.append({
            "id": event_id,
            "at": created_at.isoformat() if created_at else None,
            "action": action,
            "who": _who(who, detail),
            "query": detail.get("query") or detail.get("name"),
            "database": detail.get("database"),
            "sql": detail.get("sql"),
            "params": detail.get("params") or {},
            "outcome": detail.get("outcome"),
            "rows": detail.get("rows"),
            "truncated": bool(detail.get("truncated")),
            "durationMs": detail.get("duration_ms"),
            "error": detail.get("error"),
            "host": detail.get("host"),
            "port": detail.get("port"),
            "login": detail.get("login"),
        })
    return jsonify({"events": events})


def _who(account: str, detail: Dict[str, Any]) -> str:
    """A Slack guest asks under another member's account: the log says so."""
    if not detail.get("slack_guest"):
        return account
    guest = f"Slack user {detail['slack_user']}" if detail.get("slack_user") else "A Slack user"
    return f"{guest} with no Aurora account, through {account}"
