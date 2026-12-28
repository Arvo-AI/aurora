"""Redis tools: a fixed set of reads on the instances an admin connected.

There is deliberately no tool that takes a Redis command, and none that returns a
value stored under a key. Each tool names one operation of
``connectors.redis_connector.client``, which sends only the commands written there.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS
from connectors.redis_connector import client, instances

logger = logging.getLogger(__name__)

# Under cap_tool_output's pass-through limit, with room for its wrapping: anything
# above that limit reaches the agent as an LLM summary, not as the numbers.
MAX_OUTPUT_CHARS = PASS_THROUGH_CHARS - 2_000
_KEPT_FIELD_CHARS = 1_500
# An entry is at most about 500 characters, so this many stay under MAX_OUTPUT_CHARS.
MAX_LISTED_INSTANCES = 50
# A stored list that cannot be read is not "nothing connected".
_LOAD_FAILED = json.dumps({
    "error": "Aurora could not load its saved Redis instances (its secret store did not answer). They are still "
             "connected: try again shortly.",
    "code": "ERROR",
})

_LOGIN_NOTES = {
    client.LOGIN_READ_ONLY: "read-only login",
    client.LOGIN_CAN_WRITE: "the login could write, but Aurora only sends read commands",
}


def is_redis_connected(user_id: str) -> bool:
    """True when this user may read at least one connected instance."""
    return any(instances.allowed(user_id, r["account_id"]) for r in instances.list_instances(user_id))


def _listed(record: Dict[str, Any]) -> Dict[str, Any]:
    entry = {
        "instance": instances.display_name(record),
        "id": record["account_id"],
        "engine": record.get("engine"),
        "version": record.get("version"),
        "mode": record.get("mode"),
        "login": _LOGIN_NOTES.get(record.get("login_access")),
    }
    return {key: value for key, value in entry.items() if value}


def _dump(body: Dict[str, Any]) -> str:
    text = json.dumps(body, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    # Every operation bounds what it returns, so this is a backstop, not the usual path.
    # Only what is long (a list of keys or entries) is cut. Every short field is kept whole:
    # where the result came from, where a scan goes on, its note and what it could not read.
    kept = {key: value for key, value in body.items() if len(json.dumps(value, default=str)) <= _KEPT_FIELD_CHARS}
    size = MAX_OUTPUT_CHARS - 1_000
    while True:
        cut = json.dumps({
            **kept,
            "truncated": True,
            "truncation_note": "The result was too large to show whole. Ask for fewer entries or a narrower pattern.",
            "preview": text[:size],
        }, default=str)
        # The preview is escaped a second time here, which can double it: shorten until it fits.
        if len(cut) <= MAX_OUTPUT_CHARS or size <= 0:
            return cut
        size = max(0, size - max(1_000, len(cut) - MAX_OUTPUT_CHARS))


def _read(user_id: Optional[str], operation: str, instance: Optional[str], node: Optional[str], **arguments: Any) -> str:
    """Pick the instance, run one operation on it, and answer in JSON. Never raises."""
    if not user_id:
        return json.dumps({"error": "User context not available"})
    try:
        record = instances.resolve(user_id, instances.list_instances(user_id, raise_on_error=True), instance)
    except instances.InstanceAccessError as exc:
        return json.dumps({"error": exc.message, "code": exc.code})
    except Exception:
        return _LOAD_FAILED
    # First, so that a result cut short still says where it came from.
    body: Dict[str, Any] = {"instance": instances.display_name(record), "id": record["account_id"]}
    if node:
        body["node"] = node
    try:
        body.update(client.read(client.Target.from_record(record), operation, node=node, **arguments))
    except client.RedisError as exc:
        body.update({"error": exc.message, "code": exc.kind.upper()})
    except Exception:
        logger.exception("[Redis] %s failed", operation)
        body.update({"error": "Unexpected error reading Redis", "code": "ERROR"})
    return _dump(body)


_INSTANCE_HELP = (
    "The instance to read: its name or id (host:port) from redis_list_instances. "
    "Optional when only one instance is connected."
)
_NODE_HELP = (
    "For a cluster only: the address of one node, exactly as redis_overview lists it under cluster.nodes. "
    "Omit to read the node the saved endpoint answers on."
)


class RedisListInstancesArgs(BaseModel):
    pass


class RedisInstanceArgs(BaseModel):
    instance: Optional[str] = Field(default=None, description=_INSTANCE_HELP)
    node: Optional[str] = Field(default=None, description=_NODE_HELP)


class RedisSlowlogArgs(RedisInstanceArgs):
    count: int = Field(default=20, description=f"How many of the latest slow commands to read (1-{client.MAX_SLOWLOG_ENTRIES}).")


class RedisScanKeysArgs(RedisInstanceArgs):
    pattern: str = Field(
        default="*",
        description="Glob pattern for key names, for example session:* or cache:user:*.",
    )
    cursor: str = Field(
        default="0",
        description="Where to go on: the next_cursor of an earlier result for the same instance, node, db and pattern. "
                    "Leave at 0 to start.",
    )
    limit: int = Field(default=20, description=f"How many keys to describe (1-{client.MAX_KEYS}).")
    db: int = Field(default=0, description="Database number. Leave at 0 unless redis_overview lists keys in another.")


def redis_list_instances(*, user_id: Optional[str] = None, **kwargs: Any) -> str:
    """The Redis instances this user may read. Makes no call to Redis."""
    if not user_id:
        return json.dumps({"error": "User context not available"})
    try:
        stored = instances.list_instances(user_id, raise_on_error=True)
    except Exception:
        return _LOAD_FAILED
    records = [r for r in stored if instances.allowed(user_id, r["account_id"])]
    if not records:
        return json.dumps({"error": "No Redis instance is connected that you may use", "code": "NOT_CONNECTED"})
    body: Dict[str, Any] = {"instances": [_listed(record) for record in records[:MAX_LISTED_INSTANCES]], "count": len(records)}
    if len(records) > MAX_LISTED_INSTANCES:
        body["note"] = f"Only the first {MAX_LISTED_INSTANCES} are listed. Any of the others can still be read by its name or id."
    return json.dumps(body)


def redis_overview(instance: Optional[str] = None, node: Optional[str] = None, *, user_id: Optional[str] = None, **kwargs: Any) -> str:
    return _read(user_id, "overview", instance, node)


def redis_slowlog(
    instance: Optional[str] = None, node: Optional[str] = None, count: int = 20, *, user_id: Optional[str] = None, **kwargs: Any,
) -> str:
    return _read(user_id, "slowlog", instance, node, count=_whole(count, 20))


def redis_clients(instance: Optional[str] = None, node: Optional[str] = None, *, user_id: Optional[str] = None, **kwargs: Any) -> str:
    return _read(user_id, "clients", instance, node)


def redis_scan_keys(
    instance: Optional[str] = None,
    node: Optional[str] = None,
    pattern: str = "*",
    limit: int = 20,
    db: int = 0,
    cursor: str = "0",
    *,
    user_id: Optional[str] = None,
    **kwargs: Any,
) -> str:
    return _read(
        user_id, "scan_keys", instance, node,
        pattern=pattern, limit=_whole(limit, 20), db=max(_whole(db, 0), 0), cursor=str(cursor),
    )


def _whole(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
