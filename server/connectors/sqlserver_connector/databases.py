"""The org's SQL Server databases: stored in Vault, one connection row each.

A database's id is ``host:port/database``. It is the scope a team is granted on
the Access tab, so a team can be given production and not staging.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

from utils.log_sanitizer import hash_for_log

logger = logging.getLogger(__name__)

PROVIDER = "sqlserver"
MAX_NAME_LENGTH = 100

DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 300
DEFAULT_ROW_LIMIT = 500
MAX_ROW_LIMIT = 5_000

_DENIAL = (
    "You don't have access to SQL Server. "
    "Ask an admin to change this permission in org Settings, on the Access tab."
)


class DatabaseAccessError(Exception):
    """The caller named a database they cannot use, or none can be picked."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


def account_id_for(host: str, port: int, database: str) -> str:
    return f"{host.strip().lower()}:{int(port)}/{database.strip().lower()}"


def clamp(value: Any, default: int, low: int, high: int) -> int:
    """A setting from the form. Blank means the default; out of range is refused."""
    if value is None or value == "":
        return default
    number = int(value)
    if number < low or number > high:
        raise ValueError(f"must be between {low} and {high}")
    return number


def _normalize(item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    required = ("host", "database", "username", "password")
    if not all(isinstance(item.get(key), str) and item.get(key) for key in required):
        return None
    try:
        port = int(item.get("port") or 1433)
    except (TypeError, ValueError):
        return None
    name = item.get("name")
    return {
        "account_id": account_id_for(item["host"], port, item["database"]),
        "name": name if isinstance(name, str) and name else None,
        "host": item["host"],
        "port": port,
        "database": item["database"],
        "username": item["username"],
        "password": item["password"],
        "trust_server_certificate": bool(item.get("trust_server_certificate")),
        "timeout_seconds": int(item.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
        "row_limit": int(item.get("row_limit") or DEFAULT_ROW_LIMIT),
        "version": item.get("version"),
        "edition": item.get("edition"),
        "can_write": bool(item.get("can_write")),
        "validated_at": item.get("validated_at"),
    }


def display_name(record: Dict[str, Any]) -> str:
    return record.get("name") or f"{record.get('database')} on {record.get('host')}"


def summary(record: Dict[str, Any]) -> Dict[str, Any]:
    """Everything but the password. Safe for the browser and the agent."""
    return {
        "accountId": record["account_id"],
        "name": record.get("name"),
        "displayName": display_name(record),
        "host": record.get("host"),
        "port": record.get("port"),
        "database": record.get("database"),
        "username": record.get("username"),
        "trustServerCertificate": bool(record.get("trust_server_certificate")),
        "timeoutSeconds": record.get("timeout_seconds"),
        "rowLimit": record.get("row_limit"),
        "version": record.get("version"),
        "edition": record.get("edition"),
        "canWrite": bool(record.get("can_write")),
        "validatedAt": record.get("validated_at"),
    }


def list_databases(user_id: str, *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
    from utils.auth.token_management import get_token_data

    try:
        creds = get_token_data(user_id, PROVIDER, raise_on_error=raise_on_error)
    except Exception:
        # A caller about to write the list back must not take a Vault error for "none".
        if raise_on_error:
            raise
        logger.exception("Failed to load SQL Server databases for user %s", hash_for_log(user_id))
        return []
    if not isinstance(creds, dict) or not isinstance(creds.get("databases"), list):
        return []
    records = [_normalize(item) for item in creds["databases"]]
    return [record for record in records if record]


def store_databases(user_id: str, records: List[Dict[str, Any]]) -> None:
    from utils.auth.token_management import store_tokens_in_db
    from utils.db.org_scope import resolve_org

    clean = [r for r in (_normalize(item) for item in records) if r]
    if not clean:
        raise ValueError("no SQL Server databases")
    org_id = resolve_org(user_id)
    if not org_id:
        raise RuntimeError("SQL Server databases belong to an organization")
    # The list is the org's: one secret named after the org, whoever saves it, so
    # a save by another admin replaces it instead of leaving a copy behind.
    safe_org = "".join(c for c in org_id if c.isalnum() or c in "-_")
    # Nothing to discover: a database is only ever read through approved queries.
    store_tokens_in_db(
        user_id, {"databases": clean}, PROVIDER, org_id=org_id, schedule_prediscovery=False,
        secret_name=f"aurora-dev-org-{safe_org}-{PROVIDER}-token",
    )
    sync_connections(user_id, clean)


def sync_connections(user_id: str, records: List[Dict[str, Any]]) -> None:
    """One active connection row per stored database, so the Access tab lists each one."""
    from utils.db.connection_utils import (
        delete_connection_secret,
        get_all_user_connections,
        save_connection_metadata,
    )

    wanted = [r["account_id"] for r in records]
    existing = get_all_user_connections(user_id, PROVIDER, raise_on_error=True)
    if {row.get("account_id") for row in existing} == set(wanted):
        return
    for account_id in wanted:
        if not save_connection_metadata(
            user_id, PROVIDER, account_id, connection_method="sql_login", status="active",
        ):
            raise RuntimeError("failed to save SQL Server connection")
    for row in existing:
        account_id = row.get("account_id")
        if account_id and account_id not in wanted:
            if not delete_connection_secret(user_id, PROVIDER, account_id):
                raise RuntimeError("failed to retire SQL Server connection")


def retire_connections(user_id: str) -> None:
    """Mark every SQL Server connection row inactive. Used when the last database is removed."""
    from utils.db.connection_utils import delete_connection_secret, get_all_user_connections

    for row in get_all_user_connections(user_id, PROVIDER, raise_on_error=True):
        account_id = row.get("account_id")
        if account_id and not delete_connection_secret(user_id, PROVIDER, account_id):
            raise RuntimeError("failed to retire SQL Server connection")


def allowed(user_id: str, account_id: str = "") -> bool:
    """Whether this caller's role and team may use this database ("" asks about any)."""
    from utils.auth.connector_access import may_use

    try:
        return bool(may_use(user_id, PROVIDER, account_id))
    # A failed lookup must not open a database this team was never granted.
    except Exception:
        logger.warning("SQL Server access check failed for user %s", hash_for_log(user_id))
        return False


def denial(user_id: str) -> str:
    from utils.auth.connector_access import denial_text

    try:
        return denial_text(user_id, PROVIDER)
    except Exception:
        return _DENIAL


def find(records: List[Dict[str, Any]], selector: str) -> Optional[Dict[str, Any]]:
    """Match the id, or the name the database was saved under, ignoring case."""
    key = (selector or "").strip().lower()
    if not key:
        return None
    for record in records:
        if record["account_id"] == key:
            return record
    for record in records:
        if (record.get("name") or "").lower() == key:
            return record
    return None


def resolve(user_id: str, records: List[Dict[str, Any]], selector: Optional[str]) -> Dict[str, Any]:
    """The database this call runs on. With one granted database, naming it is optional."""
    permitted = [r for r in records if allowed(user_id, r["account_id"])]
    if selector and selector.strip():
        match = find(records, selector)
        if match is None:
            names = ", ".join(display_name(r) for r in permitted) or "none"
            raise DatabaseAccessError(f"No connected database is called {selector}. Yours: {names}", "UNKNOWN_DATABASE")
        if match not in permitted:
            raise DatabaseAccessError(denial(user_id), "CONNECTOR_DENIED")
        return match
    if not permitted:
        if records:
            raise DatabaseAccessError(denial(user_id), "CONNECTOR_DENIED")
        raise DatabaseAccessError("SQL Server is not connected", "NOT_CONNECTED")
    if len(permitted) > 1:
        names = ", ".join(display_name(r) for r in permitted)
        raise DatabaseAccessError(f"Several databases are connected. Pick one: {names}", "DATABASE_REQUIRED")
    return permitted[0]


_LOCK_TTL_SECONDS = 30
_LOCK_WAIT_SECONDS = 10


class DatabasesBusyError(Exception):
    """Another change to this org's database list is in progress."""


@contextmanager
def databases_lock(user_id: str) -> Iterator[None]:
    """Hold one lock across reading, changing and writing the org's database list.

    The list is one Vault secret. Without the lock, two admins adding a database
    at once would each write back a list without the other's.
    """
    from utils.cache.redis_client import get_redis_client
    from utils.db.org_scope import resolve_org

    client = get_redis_client()
    if client is None:
        # Refused rather than risk losing another admin's change. Runs still work.
        logger.warning("SQL Server database list not changed: Redis unavailable for the lock")
        raise DatabasesBusyError("Redis unavailable")
    lock = client.lock(
        f"sqlserver:databases:{resolve_org(user_id) or f'user:{user_id}'}",
        timeout=_LOCK_TTL_SECONDS,
        blocking_timeout=_LOCK_WAIT_SECONDS,
    )
    if not lock.acquire():
        raise DatabasesBusyError("another SQL Server change is in progress")
    try:
        yield
    finally:
        try:
            lock.release()
        except Exception:
            logger.warning("SQL Server database list lock was already released")
