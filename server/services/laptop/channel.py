"""Hands commands to a laptop and waits for the answer, through Redis.

The laptop only ever calls out: it polls for work over HTTPS and posts results
back. Nothing connects to it. A command waits in a per-laptop list until the
next poll picks it up; the caller blocks on a per-command result key.

Redis rather than an in-process table, because the code that wants a command
run (a Celery worker, the chat process) is never the process that holds the
laptop's HTTP request.
"""

import json
import logging
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Set

from utils.cache.redis_client import get_redis_client

logger = logging.getLogger(__name__)

# A laptop counts as connected for this long after its last poll. The CLI polls
# every few seconds while idle, so two missed polls are tolerated.
LIVE_TTL_SECONDS = 30
# After a command is queued the laptop is told to poll quickly for a while:
# an investigation sends commands in bursts.
HOT_TTL_SECONDS = 45
POLL_HOT_MS = 400
POLL_IDLE_MS = 2500
# How long a queued command may wait to be picked up before the caller gives up.
PICKUP_SECONDS = 12
MAX_COMMANDS_PER_POLL = 4
# A caller waits for its command, and the caller is a worker that could be
# running an investigation. So the number of commands waiting on a laptop is
# limited: per laptop to the batch it is running and the batch it takes next,
# and across the install to LAPTOP_MAX_DISPATCHES (default below). A command
# over either limit is turned away at once instead of holding a worker.
MAX_IN_FLIGHT_PER_LAPTOP = 2 * MAX_COMMANDS_PER_POLL
DEFAULT_MAX_DISPATCHES = 16
MAX_OUTPUT_BYTES = 512 * 1024
MAX_TIMEOUT_SECONDS = 120


class LaptopUnavailable(Exception):
    """No answer can come: Redis is down, or the laptop stopped polling."""


class LaptopTimeout(Exception):
    """The laptop took the command and did not answer in time."""


class LaptopBusy(Exception):
    """As many commands as may wait on a laptop are waiting. Nothing was sent."""


def _queue(install_id: str) -> str:
    return "laptop:q:%s" % install_id


def _result(command_id: str) -> str:
    return "laptop:r:%s" % command_id


def _owner(command_id: str) -> str:
    return "laptop:o:%s" % command_id


def _live(install_id: str) -> str:
    return "laptop:live:%s" % install_id


def _hot(install_id: str) -> str:
    return "laptop:hot:%s" % install_id


def _busy(install_id: str) -> str:
    return "laptop:busy:%s" % install_id


_BUSY_ALL = "laptop:busy:all"


def max_dispatches() -> int:
    """How many laptop commands may be waiting across the whole install."""
    import os
    try:
        return max(1, int(os.getenv("LAPTOP_MAX_DISPATCHES", "") or DEFAULT_MAX_DISPATCHES))
    except ValueError:
        return DEFAULT_MAX_DISPATCHES


def _take_slot(client, install_id: str, command_id: str, timeout_seconds: int) -> None:
    """Count this command as waiting, or raise LaptopBusy.

    Each waiting command is a member of two sorted sets, scored with the time
    by which its caller has certainly stopped waiting. A worker that dies
    mid-command therefore frees its place by itself.
    """
    now = time.time()
    until = now + PICKUP_SECONDS + timeout_seconds + 30
    pipe = client.pipeline()
    for key in (_busy(install_id), _BUSY_ALL):
        pipe.zremrangebyscore(key, "-inf", now)
        pipe.zadd(key, {command_id: until})
        pipe.zcard(key)
        pipe.expire(key, PICKUP_SECONDS + MAX_TIMEOUT_SECONDS + 60)
    counts = pipe.execute()
    on_laptop, everywhere = int(counts[2] or 0), int(counts[6] or 0)
    if on_laptop > MAX_IN_FLIGHT_PER_LAPTOP or everywhere > max_dispatches():
        _free_slot(client, install_id, command_id)
        raise LaptopBusy(
            "the laptop is already running as many commands as it takes at once"
            if on_laptop > MAX_IN_FLIGHT_PER_LAPTOP else
            "Aurora is already waiting on as many laptop commands as it runs at once")


def _free_slot(client, install_id: str, command_id: str) -> None:
    try:
        pipe = client.pipeline()
        pipe.zrem(_busy(install_id), command_id)
        pipe.zrem(_BUSY_ALL, command_id)
        pipe.execute()
    except Exception:
        # The place expires by itself; the caller's result matters more.
        logger.debug("could not free a laptop dispatch slot", exc_info=True)


def mark_live(install_id: str) -> bool:
    """Record a poll. True when this is the first one after being away."""
    client = get_redis_client()
    if client is None:
        return False
    was_live = client.exists(_live(install_id))
    client.set(_live(install_id), int(time.time()), ex=LIVE_TTL_SECONDS)
    return not was_live


def is_live(install_id: str) -> bool:
    client = get_redis_client()
    return bool(client and client.exists(_live(install_id)))


def live_ids(install_ids: Iterable[str]) -> Set[str]:
    ids = list(install_ids)
    client = get_redis_client()
    if client is None or not ids:
        return set()
    values = client.mget([_live(i) for i in ids])
    return {i for i, value in zip(ids, values) if value is not None}


def poll_interval_ms(install_id: str) -> int:
    client = get_redis_client()
    if client is not None and client.exists(_hot(install_id)):
        return POLL_HOT_MS
    return POLL_IDLE_MS


def dispatch(install_id: str, argv: List[str], timeout_seconds: int) -> Dict[str, Any]:
    """Queue *argv* for the laptop and return its result dict.

    Raises LaptopBusy when too many commands are already waiting (nothing is
    sent), LaptopUnavailable when nothing picks the command up, and
    LaptopTimeout when it was picked up and no result came back.
    """
    client = get_redis_client()
    if client is None:
        raise LaptopUnavailable("the command queue is unavailable")
    timeout_seconds = max(1, min(int(timeout_seconds or 60), MAX_TIMEOUT_SECONDS))
    command_id = uuid.uuid4().hex
    _take_slot(client, install_id, command_id, timeout_seconds)
    try:
        return _send(client, install_id, command_id, argv, timeout_seconds)
    finally:
        _free_slot(client, install_id, command_id)


def _send(client, install_id: str, command_id: str, argv: List[str],
          timeout_seconds: int) -> Dict[str, Any]:
    payload = json.dumps({
        "id": command_id,
        "argv": argv,
        "timeout_s": timeout_seconds,
        "expires_at": time.time() + PICKUP_SECONDS,
    })
    pipe = client.pipeline()
    pipe.rpush(_queue(install_id), payload)
    pipe.expire(_queue(install_id), 120)
    pipe.set(_hot(install_id), "1", ex=HOT_TTL_SECONDS)
    pipe.execute()

    answer = client.blpop(_result(command_id), timeout=PICKUP_SECONDS)
    if answer is None:
        # Still queued means no poll came for it; gone means a laptop has it.
        if client.lrem(_queue(install_id), 1, payload):
            raise LaptopUnavailable("the laptop did not pick the command up")
        answer = client.blpop(_result(command_id), timeout=timeout_seconds + 5)
        if answer is None:
            client.delete(_owner(command_id))
            raise LaptopTimeout("the laptop did not answer within %d seconds" % timeout_seconds)
    try:
        result = json.loads(answer[1])
    except (TypeError, ValueError):
        raise LaptopUnavailable("the laptop returned an unreadable result")
    if not isinstance(result, dict) or result.get("dropped"):
        raise LaptopUnavailable("the laptop did not pick the command up in time")
    return result


def next_commands(install_id: str) -> List[Dict[str, Any]]:
    """Commands waiting for this laptop, oldest first. Expired ones are dropped."""
    client = get_redis_client()
    if client is None:
        return []
    commands: List[Dict[str, Any]] = []
    now = time.time()
    while len(commands) < MAX_COMMANDS_PER_POLL:
        raw = client.lpop(_queue(install_id))
        if raw is None:
            break
        try:
            command = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(command, dict) or not isinstance(command.get("id"), str):
            continue
        if command.get("expires_at", 0) < now:
            # Its caller may still be waiting: say so instead of leaving it to time out.
            client.rpush(_result(command["id"]), json.dumps({"dropped": True}))
            client.expire(_result(command["id"]), 60)
            continue
        # Only the laptop that was handed a command may answer it.
        client.set(_owner(command["id"]), install_id, ex=MAX_TIMEOUT_SECONDS + 60)
        commands.append({
            "id": command["id"], "argv": command["argv"], "timeout_s": command["timeout_s"],
        })
    return commands


def _clip(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= MAX_OUTPUT_BYTES:
        return text
    return encoded[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")


def post_result(install_id: str, result: Dict[str, Any]) -> bool:
    """Deliver one result to whoever is waiting. False when it is not this laptop's to give."""
    client = get_redis_client()
    command_id = result.get("id") if isinstance(result, dict) else None
    if client is None or not isinstance(command_id, str) or len(command_id) != 32:
        return False
    if client.get(_owner(command_id)) != install_id:
        return False
    client.delete(_owner(command_id))
    exit_code = result.get("exit_code")
    stdout = _clip(result.get("stdout"))
    stderr = _clip(result.get("stderr"))
    body = json.dumps({
        "exit_code": exit_code if isinstance(exit_code, int) else None,
        "stdout": stdout,
        "stderr": stderr,
        "refused": _clip(result.get("refused"))[:500],
        "timed_out": bool(result.get("timed_out")),
        "truncated": bool(result.get("truncated"))
                     or len(stdout) < len(result.get("stdout") or "")
                     or len(stderr) < len(result.get("stderr") or ""),
        "duration_ms": result.get("duration_ms") if isinstance(result.get("duration_ms"), int) else None,
    })
    pipe = client.pipeline()
    pipe.rpush(_result(command_id), body)
    pipe.expire(_result(command_id), 120)
    pipe.execute()
    return True
