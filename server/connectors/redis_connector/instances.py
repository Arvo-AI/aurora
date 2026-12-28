"""The org's Redis instances: stored in Vault as one list, one connection row each.

An instance's id is ``host:port``. It is the scope a role or team is granted on the
Access tab, so a team can be given one instance and not another.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

from connectors.redis_connector.client import AUTH_ENTRA, AUTH_PASSWORD
from utils.log_sanitizer import hash_for_log

logger = logging.getLogger(__name__)

PROVIDER = "redis"
MAX_NAME_LENGTH = 100
DEFAULT_PORT = 6379

_DENIAL = (
    "You don't have access to Redis. "
    "Ask an admin to change this permission in org Settings, on the Access tab."
)


class InstanceAccessError(Exception):
    """The caller named an instance they cannot use, or none can be picked."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


def account_id_for(host: str, port: int) -> str:
    return f"{host.strip().lower()}:{int(port)}"


def _normalize(item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict) or not isinstance(item.get("host"), str) or not item["host"]:
        return None
    try:
        port = int(item.get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return None
    auth = AUTH_ENTRA if item.get("auth") == AUTH_ENTRA else AUTH_PASSWORD
    name = item.get("name")

    def text(key: str) -> str:
        value = item.get(key)
        return value if isinstance(value, str) else ""

    return {
        "account_id": account_id_for(item["host"], port),
        "name": name if isinstance(name, str) and name else None,
        "host": item["host"],
        "port": port,
        "tls": bool(item.get("tls", True)),
        "auth": auth,
        "username": text("username"),
        "password": text("password"),
        "tenant_id": text("tenant_id"),
        "client_id": text("client_id"),
        "client_secret": text("client_secret"),
        "version": item.get("version"),
        "engine": item.get("engine"),
        "mode": item.get("mode"),
        "login_access": item.get("login_access"),
        "validated_at": item.get("validated_at"),
    }


def display_name(record: Dict[str, Any]) -> str:
    return record.get("name") or record.get("account_id") or "Redis"


def summary(record: Dict[str, Any]) -> Dict[str, Any]:
    """Everything but the password and the client secret. Safe for the browser and the agent."""
    return {
        "accountId": record["account_id"],
        "name": record.get("name"),
        "displayName": display_name(record),
        "host": record.get("host"),
        "port": record.get("port"),
        "tls": bool(record.get("tls")),
        "auth": record.get("auth"),
        "username": record.get("username") or None,
        "clientId": record.get("client_id") or None,
        "version": record.get("version"),
        "engine": record.get("engine"),
        "mode": record.get("mode"),
        "loginAccess": record.get("login_access"),
        "validatedAt": record.get("validated_at"),
    }


def list_instances(user_id: str, *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
    from utils.auth.token_management import get_token_data

    try:
        # Always from Vault, past the shared cache: a read that began before a save or a removal
        # can fill the cache with the older list afterwards, and a removed instance or a
        # replaced login would then stay in use until the entry expired.
        creds = get_token_data(user_id, PROVIDER, raise_on_error=raise_on_error, fresh=True)
    except Exception:
        # A caller about to write the list back must not take a Vault error for "none".
        if raise_on_error:
            raise
        logger.exception("Failed to load Redis instances for user %s", hash_for_log(user_id))
        return []
    if not isinstance(creds, dict) or not isinstance(creds.get("instances"), list):
        return []
    records = [_normalize(item) for item in creds["instances"]]
    return [record for record in records if record]


def store_instances(user_id: str, records: List[Dict[str, Any]]) -> None:
    from utils.auth.token_management import store_tokens_in_db
    from utils.db.org_scope import resolve_org

    clean = [r for r in (_normalize(item) for item in records) if r]
    if not clean:
        raise ValueError("no Redis instances")
    org_id = resolve_org(user_id)
    if not org_id:
        raise RuntimeError("Redis instances belong to an organization")
    # The list is the org's: one secret named after the org, whoever saves it, so
    # a save by another admin replaces it instead of leaving a copy behind.
    safe_org = "".join(c for c in org_id if c.isalnum() or c in "-_")
    # Nothing to discover: an instance is only read when a tool is called.
    store_tokens_in_db(
        user_id, {"instances": clean}, PROVIDER, org_id=org_id, schedule_prediscovery=False,
        secret_name=f"aurora-dev-org-{safe_org}-{PROVIDER}-token",
    )
    sync_connections(user_id, clean)


def sync_connections(user_id: str, records: List[Dict[str, Any]]) -> None:
    """One active connection row per stored instance, so the Access tab lists each one.
    With no instance left, every row is retired."""
    from utils.db.connection_utils import (
        delete_connection_secret,
        get_all_user_connections,
        save_connection_metadata,
    )

    wanted = [r["account_id"] for r in records]
    existing = get_all_user_connections(user_id, PROVIDER, raise_on_error=True)
    # Saved again for an instance that was already there: its sign-in method may have changed.
    for record in records:
        if not save_connection_metadata(
            user_id, PROVIDER, record["account_id"], connection_method=record["auth"], status="active",
        ):
            raise RuntimeError("failed to save Redis connection")
    for row in existing:
        account_id = row.get("account_id")
        if account_id and account_id not in wanted:
            if not delete_connection_secret(user_id, PROVIDER, account_id):
                raise RuntimeError("failed to retire Redis connection")


def allowed(user_id: str, account_id: str) -> bool:
    """Whether this caller's role and team may use this instance."""
    from utils.auth.connector_access import may_use

    try:
        return bool(may_use(user_id, PROVIDER, account_id))
    # A failed lookup must not open an instance this team was never granted.
    except Exception:
        logger.warning("Redis access check failed for user %s", hash_for_log(user_id))
        return False


def denial(user_id: str) -> str:
    from utils.auth.connector_access import denial_text

    try:
        return denial_text(user_id, PROVIDER)
    except Exception:
        return _DENIAL


def find(records: List[Dict[str, Any]], selector: str) -> Optional[Dict[str, Any]]:
    """Match the id (host:port), or the name the instance was saved under, ignoring case."""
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


def name_taken(records: List[Dict[str, Any]], name: Optional[str], account_id: str) -> bool:
    """Whether saving ``account_id`` under ``name`` would leave two instances answering to one
    word. An instance is picked by its name or by its id (host:port), so neither may be
    another's name or id."""
    wanted = (name or "").lower()
    return any(
        (bool(wanted) and wanted in ((r.get("name") or "").lower(), r["account_id"]))
        or account_id == (r.get("name") or "").lower()
        for r in records if r["account_id"] != account_id
    )


def resolve(user_id: str, records: List[Dict[str, Any]], selector: Optional[str]) -> Dict[str, Any]:
    """The instance this call reads. With one granted instance, naming it is optional."""
    permitted = [r for r in records if allowed(user_id, r["account_id"])]
    if selector and selector.strip():
        match = find(records, selector)
        if match is None:
            names = ", ".join(display_name(r) for r in permitted) or "none"
            raise InstanceAccessError(f"No connected Redis instance is called {selector}. Yours: {names}", "UNKNOWN_INSTANCE")
        if match not in permitted:
            raise InstanceAccessError(denial(user_id), "CONNECTOR_DENIED")
        return match
    if not permitted:
        if records:
            raise InstanceAccessError(denial(user_id), "CONNECTOR_DENIED")
        raise InstanceAccessError("Redis is not connected", "NOT_CONNECTED")
    if len(permitted) > 1:
        names = ", ".join(display_name(r) for r in permitted)
        raise InstanceAccessError(f"Several Redis instances are connected. Pick one: {names}", "INSTANCE_REQUIRED")
    return permitted[0]


# Longer than the work it covers can take: a read and a write to Vault, each of which may
# wait 30 seconds, and the connection rows. A lease that ran out would let a second change in.
_LOCK_TTL_SECONDS = 120
_LOCK_WAIT_SECONDS = 10


class InstancesBusyError(Exception):
    """Another change to this org's instance list is in progress."""


@contextmanager
def instances_lock(user_id: str) -> Iterator[None]:
    """Hold one lock across reading, changing and writing the org's instance list.

    The list is one Vault secret. Without the lock, two admins adding an instance
    at once would each write back a list without the other's.
    """
    from utils.cache.redis_client import get_redis_client
    from utils.db.org_scope import resolve_org

    client = get_redis_client()
    if client is None:
        # Refused rather than risk losing another admin's change. Reads still work.
        logger.warning("Redis instance list not changed: Aurora's own Redis is unavailable for the lock")
        raise InstancesBusyError("lock unavailable")
    lock = client.lock(
        f"redis-connector:instances:{resolve_org(user_id) or f'user:{user_id}'}",
        timeout=_LOCK_TTL_SECONDS,
        blocking_timeout=_LOCK_WAIT_SECONDS,
    )
    if not lock.acquire():
        raise InstancesBusyError("another Redis change is in progress")
    try:
        yield
    finally:
        try:
            lock.release()
        except Exception:
            logger.warning("Redis instance list lock was already released")
