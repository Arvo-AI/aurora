"""Redis connector: the instances Aurora may read during an investigation.

Blueprint: redis_bp
Prefix: /redis
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from flask import Blueprint, jsonify, request

from chat.backend.agent.tools.mcp_tools import clear_credentials_cache
from connectors.redis_connector import client, instances
from utils.auth.connector_access import forget_scopes
from utils.auth.enforcer import enforce_with_reload
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import hash_for_log
from utils.secrets.secret_ref_utils import delete_user_secret

logger = logging.getLogger(__name__)

redis_bp = Blueprint("redis_connector", __name__)

# Fail a dead instance fast so it does not hold the page while the others answer.
_STATUS_TIMEOUT = 4
# Under the 20 seconds the browser waits for an answer.
_STATUS_BUDGET_SECONDS = 12
_BUSY = "Another change to Redis instances is in progress. Try again in a moment."
_NOT_GRANTED = "Your role or team was not granted this Redis instance. Ask an admin to change it on the Access tab."
_LOAD_FAILED = "Failed to load Redis instances"
_ADMIN_REMOVES = (
    "Removing this instance would also remove its Access rules, which only an admin can change. "
    "Ask an admin to remove it."
)


class _Invalid(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _text(payload: Dict[str, Any], key: str, label: str, *, required: bool, limit: int = 256, strip: bool = True) -> str:
    value = payload.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > limit:
        raise _Invalid(f"{label} is invalid")
    if strip:
        value = value.strip()
    # A secret too: sent to the address the form names, each line of it would arrive there
    # as a line of its own.
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _Invalid(f"{label} cannot contain a line break or a control character")
    if required and not value:
        raise _Invalid(f"{label} is required")
    return value


def _incoming(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The form's fields, checked."""
    host = _text(payload, "host", "Host", required=True)
    if not client.valid_host(host):
        raise _Invalid("Host: a host name or IP address, without a scheme or a port")
    try:
        port = int(instances.DEFAULT_PORT if payload.get("port") in (None, "") else payload["port"])
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise _Invalid("Port must be between 1 and 65535")
    name = _text(payload, "name", "Name", required=False, limit=instances.MAX_NAME_LENGTH)
    record: Dict[str, Any] = {
        "name": name or None,
        "host": host,
        "port": port,
        "tls": payload.get("tls") is not False,
    }
    if payload.get("auth") == client.AUTH_ENTRA:
        tenant = _text(payload, "tenantId", "Tenant ID", required=True)
        if not client.valid_tenant(tenant):
            raise _Invalid("Tenant ID: the directory (tenant) ID, or the tenant's domain name")
        if not record["tls"]:
            raise _Invalid("Microsoft Entra sign-in needs TLS: Azure accepts a token only on an encrypted connection")
        record.update({
            "auth": client.AUTH_ENTRA,
            "tenant_id": tenant,
            "client_id": _text(payload, "clientId", "Client ID", required=True),
            # Not stripped: spaces can be part of a secret.
            "client_secret": _text(payload, "clientSecret", "Client secret", required=True, limit=1000, strip=False),
        })
    else:
        record.update({
            "auth": client.AUTH_PASSWORD,
            "username": _text(payload, "username", "User name", required=False),
            "password": _text(payload, "password", "Password", required=False, limit=4000, strip=False),
        })
        if record["username"] and not record["password"]:
            raise _Invalid("Password is required with a user name")
    return record


def _hidden(index: int, record: Dict[str, Any]) -> Dict[str, Any]:
    """An instance this caller was not granted: enough to know it exists, nothing about
    where it is. Its id is host:port, so it is replaced by a key for the list."""
    return {
        "accountId": f"not-granted-{index}",
        "displayName": record.get("name") or "An instance your team was not granted",
        "allowed": False,
    }


def _stored_listing(user_id: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    items = []
    for index, record in enumerate(records):
        if instances.allowed(user_id, record["account_id"]):
            items.append({**instances.summary(record), "allowed": True})
        else:
            items.append(_hidden(index, record))
    return {"connected": bool(records), "instances": items}


def _live(item: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
    """Add whether the instance answers now. A failure stays on its own row."""
    try:
        client.ping(client.Target.from_record(record), _STATUS_TIMEOUT)
        return {**item, "valid": True}
    except client.RedisError as exc:
        return {**item, "valid": False, "error": exc.message}
    except Exception:
        logger.exception("[Redis] Status check failed unexpectedly")
        return {**item, "valid": False, "error": "Could not check this instance"}


@redis_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    """Every connected instance, and whether each answers. One dead instance does not hide the others."""
    records, failure = _load_for_change(user_id)
    if failure:
        return failure
    body = _stored_listing(user_id, records)
    # An instance this caller was not granted is never contacted on their behalf.
    pairs = [(item, record) for item, record in zip(body["instances"], records) if item["allowed"]]
    if pairs:
        # The list must come back before the browser gives up, however many instances are down:
        # one that was not checked in time is shown without an answer, and can be checked again.
        pool = ThreadPoolExecutor(max_workers=min(8, len(pairs)))
        checks = [pool.submit(_live, item, record) for item, record in pairs]
        done, _late = wait(checks, timeout=_STATUS_BUDGET_SECONDS)
        pool.shutdown(wait=False, cancel_futures=True)
        by_id = {item["accountId"]: {**item, "valid": None} for item, _record in pairs}
        by_id.update({check.result()["accountId"]: check.result() for check in done})
        body["instances"] = [by_id.get(item["accountId"], item) for item in body["instances"]]
    body["aclRules"] = client.ACL_RULES
    return jsonify(body)


def _load_for_change(user_id: str):
    """(records, None), or (None, error response) when Vault cannot be read: never taken for
    'none yet', whether the list is about to be changed or only shown."""
    try:
        return instances.list_instances(user_id, raise_on_error=True), None
    except Exception:
        logger.exception("[Redis] Failed to load instances for user %s", hash_for_log(user_id))
        return None, (jsonify({"error": _LOAD_FAILED}), 500)


def _load_for_save(user_id: str, incoming: Dict[str, Any], account_id: str):
    """(records, None), or (None, error response) when the list cannot be read or this caller
    may not save this instance as given."""
    existing, failure = _load_for_change(user_id)
    if failure:
        return None, failure
    # Saving over an instance replaces its login for the whole org: the caller must be granted it.
    if any(r["account_id"] == account_id for r in existing) and not instances.allowed(user_id, account_id):
        return None, (jsonify({"error": _NOT_GRANTED, "code": "CONNECTOR_DENIED"}), 403)
    if instances.name_taken(existing, incoming["name"], account_id):
        return None, (jsonify({"error": "Another Redis instance already goes by that name, or is named after this host and port"}), 409)
    return existing, None


@redis_bp.route("/connect", methods=["POST"])
@require_permission("connectors", "write")
def connect(user_id):
    """Add an instance, or replace the login of one with the same host and port."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    try:
        incoming = _incoming(payload)
    except _Invalid as exc:
        return jsonify({"error": exc.message}), 400
    account_id = instances.account_id_for(incoming["host"], incoming["port"])

    # Checked before the instance is contacted: a caller who may not manage it must not be
    # able to try logins on it. And before the lock: an unreachable host outlasts the lock.
    _existing, failure = _load_for_save(user_id, incoming, account_id)
    if failure:
        return failure
    try:
        facts = client.probe(client.Target.from_record(incoming))
    except client.RedisError as exc:
        logger.info("[Redis] Connect check failed (%s) for user %s", exc.kind, hash_for_log(user_id))
        return jsonify({"error": exc.message}), 400

    record = {**incoming, "account_id": account_id, **facts, "validated_at": datetime.now(timezone.utc).isoformat()}
    try:
        with instances.instances_lock(user_id):
            existing, failure = _load_for_save(user_id, incoming, account_id)
            if failure:
                return failure
            current = next((r for r in existing if r["account_id"] == account_id), None)
            # A request without a name keeps the one it has; an empty name removes it.
            if current and "name" not in payload:
                record["name"] = current.get("name")
            records = [record if r["account_id"] == account_id else r for r in existing]
            if current is None:
                records.append(record)
            try:
                instances.store_instances(user_id, records)
            except Exception:
                logger.exception("[Redis] Failed to store instances for user %s", hash_for_log(user_id))
                return jsonify({"error": "Failed to store the Redis login"}), 500
    except instances.InstancesBusyError:
        return jsonify({"error": _BUSY}), 409

    logger.info("[Redis] Stored %d instance(s) for user %s", len(records), hash_for_log(user_id))
    clear_credentials_cache(user_id)
    body = _stored_listing(user_id, records)
    body.update({"success": True, "replaced": current is not None, "accountId": account_id})
    return jsonify(body)


@redis_bp.route("/disconnect", methods=["DELETE"])
@require_permission("connectors", "write")
def disconnect(user_id):
    """Remove one instance (?account=id), or every instance the caller was granted."""
    selector = request.args.get("account")
    if selector is not None and not selector.strip():
        return jsonify({"error": "Name an instance, or leave the selector out to remove all of yours"}), 400
    try:
        with instances.instances_lock(user_id):
            failure, remaining = _remove(user_id, selector)
    except instances.InstancesBusyError:
        return jsonify({"error": _BUSY}), 409
    except Exception:
        logger.exception("[Redis] Failed to disconnect for user %s", hash_for_log(user_id))
        return jsonify({"error": "Failed to disconnect Redis"}), 500
    if failure:
        return failure
    clear_credentials_cache(user_id)
    body = _stored_listing(user_id, remaining)
    body["success"] = True
    return jsonify(body)


def _remove(user_id: str, selector: Optional[str]):
    """(error response or None, the instances left). Runs under the lock."""
    records, failure = _load_for_change(user_id)
    if failure:
        return failure, []
    failure, removed = _chosen(user_id, records, selector)
    if failure:
        return failure, []
    remaining = [r for r in records if r["account_id"] not in removed]
    # The Access rules that name a removed instance go with it, so they do not apply again if
    # the same host and port is added back. They are committed only once the list is saved.
    with db_pool.get_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix="[Redis]")
        rules = _forget_rules(cur, org_id, removed, bool(remaining), user_id)
        # Access rules are an admin's to change, however they go.
        if rules and not enforce_with_reload(user_id, org_id, "admin", "access"):
            return (jsonify({"error": _ADMIN_REMOVES}), 403), []
        failure = _store_remaining(user_id, remaining)
        if failure:
            return failure, []
        conn.commit()
    return None, remaining


def _chosen(user_id: str, records: List[Dict[str, Any]], selector: Optional[str]):
    """(error response or None, the ids to remove): the one named, or all this caller was granted."""
    granted = [r for r in records if instances.allowed(user_id, r["account_id"])]
    denied = (jsonify({"error": _NOT_GRANTED, "code": "CONNECTOR_DENIED"}), 403), set()
    if not selector:
        return denied if records and not granted else (None, {r["account_id"] for r in granted})
    match = instances.find(records, selector)
    if match is not None:
        return (None, {match["account_id"]}) if match in granted else denied
    # An id that is not in the list is one whose removal stopped half-way (the list was
    # saved, what follows was not): going on finishes it, and changes nothing otherwise.
    # A name that is not in the list says nothing about which rules to remove.
    if not selector.rpartition(":")[2].strip().isdigit():
        return (jsonify({"error": f"No connected Redis instance is called {selector.strip()}"}), 404), set()
    return None, {selector.strip().lower()}


def _forget_rules(cur, org_id: str, removed, any_left: bool, user_id: str) -> int:
    """Delete the Access rules of removed instances. Returns how many went."""
    if any_left:
        return forget_scopes(cur, org_id, instances.PROVIDER, removed, user_id)
    # With no instance left every rule goes, and no "limited" marker stays behind: either
    # would close or open the next instance added before anyone had decided about it.
    cur.execute("DELETE FROM org_connector_access WHERE org_id = %s AND connector = %s", (org_id, instances.PROVIDER))
    return cur.rowcount


def _store_remaining(user_id: str, remaining: List[Dict[str, Any]]):
    if remaining:
        instances.store_instances(user_id, remaining)
        return None
    instances.sync_connections(user_id, [])
    vault_ok, rows = delete_user_secret(user_id, instances.PROVIDER)
    # (False, 0): cleanup failed before the row was removed, so the login is still stored.
    if not vault_ok and rows == 0:
        logger.error("[Redis] Disconnect failed for user %s", hash_for_log(user_id))
        return jsonify({"error": "Failed to disconnect Redis"}), 500
    return None
