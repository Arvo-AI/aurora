"""Talks to a Redis server and sends it only the commands named in this file.

There is no way to pass a command through: every request is built here, and
``_Session.call`` refuses a command that is not in ``READ_COMMANDS``. None of
them reads a value or changes anything.

The protocol is spoken directly instead of through redis-py. The address is
resolved once and checked (``utils.web.outbound``) and the socket is opened to
that address while the certificate is still verified against the host's name,
which redis-py's connection does not allow. It also means nothing is sent that
is not written below: a client library adds commands of its own when it connects.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import socket
import ssl
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from utils.web.outbound import allowed_private_host, checked_addresses

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5
READ_TIMEOUT_SECONDS = 10
# CLIENT LIST on a server with thousands of connections is a few megabytes.
MAX_REPLY_BYTES = 8 * 1024 * 1024

AUTH_PASSWORD = "password"
AUTH_ENTRA = "entra"

# Everything a tool can send. AUTH and SELECT are sent while signing in, and the
# write check (below) sends MULTI, one DEL that is never executed, and DISCARD.
READ_COMMANDS = frozenset({
    "PING", "INFO", "DBSIZE", "SCAN", "TYPE", "TTL",
    "STRLEN", "LLEN", "SCARD", "ZCARD", "HLEN", "XLEN",
    "MEMORY USAGE", "SLOWLOG GET", "LATENCY LATEST", "CLIENT LIST", "CLUSTER NODES",
})

# What the login needs, as a Redis ACL rule. The page shows it for the admin to copy.
# No command here returns a value, so a login limited to it cannot read one either.
ACL_RULES = (
    "~* -@all +ping +info +dbsize +scan +type +ttl +strlen +llen +scard +zcard +hlen +xlen "
    "+memory|usage +slowlog|get +latency|latest +client|list +cluster|nodes +select +multi +discard"
)

LOGIN_READ_ONLY = "read_only"
LOGIN_CAN_WRITE = "can_write"
LOGIN_UNKNOWN = "unknown"

_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
_ENTRA_SCOPE = "https://redis.azure.com/.default"
_ENTRA_CODE = re.compile(r"AADSTS\d+")
_LENGTH_COMMANDS = {"string": "STRLEN", "list": "LLEN", "set": "SCARD", "zset": "ZCARD", "hash": "HLEN", "stream": "XLEN"}


class RedisError(Exception):
    """A failure with a message that is safe to show: it never holds a password or a token."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class _ReplyError(Exception):
    """An error reply from the server, such as ``NOPERM ...``."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text
        self.code = text.split(" ", 1)[0].upper()


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    tls: bool = True
    auth: str = AUTH_PASSWORD
    username: str = ""
    password: str = ""
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = ""

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "Target":
        return cls(
            host=record["host"],
            port=int(record["port"]),
            tls=bool(record.get("tls", True)),
            auth=record.get("auth") or AUTH_PASSWORD,
            username=record.get("username") or "",
            password=record.get("password") or "",
            tenant_id=record.get("tenant_id") or "",
            client_id=record.get("client_id") or "",
            client_secret=record.get("client_secret") or "",
        )


@dataclass(frozen=True)
class _Node:
    """One node of a cluster: where to connect, and the name its certificate must carry."""

    host: str
    port: int
    server_name: str


def valid_host(host: str) -> bool:
    return bool(_HOST.match(host or ""))


def valid_tenant(tenant: str) -> bool:
    return bool(_TENANT.match(tenant or ""))


# --- the protocol -----------------------------------------------------------------------------


class _Session:
    """One connection. Replies are RESP2, which is what a server speaks until asked otherwise."""

    def __init__(self, sock: socket.socket, target: "Target"):
        self._sock = sock
        self.target = target
        self._file = sock.makefile("rb")
        self._read = 0

    def close(self) -> None:
        for closing in (self._file.close, self._sock.close):
            try:
                closing()
            except OSError:
                pass  # Nothing is kept on this connection: a failed close loses nothing.

    def call(self, *args: Any) -> Any:
        """Send one of READ_COMMANDS and return its reply."""
        name = str(args[0]).upper()
        two_words = f"{name} {str(args[1]).upper()}" if len(args) > 1 else name
        if name not in READ_COMMANDS and two_words not in READ_COMMANDS:
            raise RedisError("refused", f"{name} is not a command Aurora sends to Redis")
        return self.send(*args)

    def send(self, *args: Any) -> Any:
        """Send a command as written. Only for this module: tools go through call()."""
        self._read = 0
        parts = [b"*%d\r\n" % len(args)]
        for arg in args:
            data = arg if isinstance(arg, bytes) else str(arg).encode("utf-8", "surrogateescape")
            parts.append(b"$%d\r\n%s\r\n" % (len(data), data))
        self._sock.sendall(b"".join(parts))
        reply = self._reply()
        if isinstance(reply, _ReplyError):
            raise reply
        return reply

    def _line(self) -> bytes:
        line = self._file.readline(MAX_REPLY_BYTES + 2)
        self._count(len(line))
        if not line.endswith(b"\r\n"):
            raise RedisError("protocol", "The server closed the connection or did not answer as Redis")
        return line[:-2]

    def _count(self, size: int) -> None:
        self._read += size
        if self._read > MAX_REPLY_BYTES:
            raise RedisError("too_large", "The reply was too large to read")

    def _reply(self) -> Any:
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return _text(rest)
        if kind == b"-":
            return _ReplyError(_text(rest))
        try:
            if kind == b":":
                return int(rest)
            if kind == b"$":
                size = int(rest)
                if size < 0:
                    return None
                self._count(size + 2)
                data = self._file.read(size + 2)
                if len(data) != size + 2:
                    raise RedisError("protocol", "The server closed the connection in the middle of a reply")
                return _text(data[:-2])
            if kind == b"*":
                size = int(rest)
                return None if size < 0 else [self._reply() for _ in range(size)]
        except ValueError:
            pass  # Not a number where the protocol has one: reported below.
        raise RedisError("protocol", "The server did not answer as Redis")


def _text(raw: bytes) -> str:
    # A key name need not be text. Bytes that are not UTF-8 are written out, not dropped.
    return raw.decode("utf-8", "backslashreplace")


# --- signing in -------------------------------------------------------------------------------


def _entra_login(target: Target) -> Tuple[str, str]:
    """(user name, password) for Azure: the service principal's object id and a token for it."""
    if not valid_tenant(target.tenant_id):
        raise RedisError("config", "The tenant ID is not a directory ID or a domain name")
    try:
        response = requests.post(
            f"https://login.microsoftonline.com/{target.tenant_id}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": target.client_id,
                "client_secret": target.client_secret,
                "scope": _ENTRA_SCOPE,
            },
            timeout=READ_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise RedisError("entra", "Could not reach Microsoft Entra to sign in") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    token = body.get("access_token") if isinstance(body, dict) else None
    if response.status_code != 200 or not isinstance(token, str):
        # The description names what is wrong (AADSTS7000215: wrong secret). Only its code is
        # shown: the rest repeats the ids that were sent.
        code = _ENTRA_CODE.search(str(body.get("error_description", "")) if isinstance(body, dict) else "")
        detail = f" ({code.group(0)})" if code else ""
        raise RedisError("entra", f"Microsoft Entra rejected the tenant ID, client ID or client secret{detail}")
    object_id = _token_object_id(token)
    if not object_id:
        raise RedisError("entra", "Microsoft Entra signed in, but its token names no service principal")
    return object_id, token


def _token_object_id(token: str) -> Optional[str]:
    """The ``oid`` claim. Azure takes it as the Redis user name. Not verified here: Redis does that."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return None
    object_id = claims.get("oid") if isinstance(claims, dict) else None
    return object_id if isinstance(object_id, str) and object_id else None


def _login(target: Target) -> Tuple[str, str]:
    if target.auth == AUTH_ENTRA:
        return _entra_login(target)
    return target.username, target.password


def _sign_in(session: _Session, target: Target, username: str, password: str, db: int) -> None:
    if password:
        try:
            session.send("AUTH", *([username] if username else []), password)
        except _ReplyError as exc:
            raise _auth_error(exc, target, username) from None
    if db:
        try:
            session.send("SELECT", int(db))
        except _ReplyError as exc:
            if exc.code == "NOAUTH":
                raise _reply_error(exc, "SELECT") from None
            raise RedisError("config", f"This instance has no database {int(db)}") from None


def _auth_error(exc: _ReplyError, target: Target, username: str) -> RedisError:
    text = exc.text.lower()
    if "without any password configured" in text or "no password is set" in text:
        return RedisError("auth", "This instance has no password. Leave the user name and password blank.")
    if target.auth == AUTH_ENTRA:
        return RedisError(
            "auth",
            "Microsoft Entra signed the service principal in, but this Redis instance refused it. In the Azure "
            f"portal, add the service principal with object ID {username} as a Redis user of this instance.",
        )
    return RedisError("auth", "Redis rejected the user name or password")


def _reply_error(exc: _ReplyError, command: str) -> RedisError:
    if exc.code == "NOAUTH":
        return RedisError("auth", "This instance needs a password")
    if exc.code == "NOPERM":
        return RedisError(
            "permission",
            f"This login is not allowed to run {command}. Give it the permissions listed on Aurora's Redis page.",
        )
    if exc.code == "LOADING":
        return RedisError("server", "Redis is still loading its data into memory and cannot answer yet")
    return RedisError("server", f"Redis answered {command} with an error: {exc.text[:300]}")


# --- connecting -------------------------------------------------------------------------------


def _addresses(target: Target, host: str, port: int) -> List[str]:
    """Resolve once, under the policy every connector's outbound connection follows: never
    loopback or link-local, private only where the operator allows it. A cluster's node is
    reached under the rule of the endpoint that named it."""
    if not valid_host(host):
        raise RedisError("config", "The host is not a valid host name or address")
    try:
        return checked_addresses(
            host, int(port), any_address=allowed_private_host(target.host) or allowed_private_host(host),
        )
    except requests.exceptions.InvalidURL:
        raise RedisError(
            "network",
            f"Aurora cannot connect to {host}: it does not resolve, or it resolves to a loopback, link-local or "
            "reserved address, or to a private one this Aurora server is not allowed to reach.",
        ) from None


def _unreachable(host: str, port: int) -> RedisError:
    aws = (
        " ElastiCache and MemoryDB have no public address: Aurora must run in their VPC or a network connected to it."
        if host.lower().rstrip(".").endswith(".amazonaws.com") else ""
    )
    return RedisError(
        "network",
        f"Could not reach {host}:{port}. Check the host and port, and that a firewall, security group or "
        f"private endpoint lets Aurora connect.{aws}",
    )


def _open(target: Target, *, node: Optional[_Node] = None, db: int = 0, timeout: float = READ_TIMEOUT_SECONDS) -> _Session:
    host, port, server_name = (node.host, node.port, node.server_name) if node else (target.host, target.port, target.host)
    username, password = _login(target)
    sock = None
    for address in _addresses(target, host, port):
        try:
            sock = socket.create_connection((address, int(port)), timeout=min(CONNECT_TIMEOUT_SECONDS, timeout))
            break
        except OSError:
            continue
    if sock is None:
        raise _unreachable(host, port)
    session = None
    try:
        if target.tls:
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = context.wrap_socket(sock, server_hostname=server_name)
        sock.settimeout(timeout)
        session = _Session(sock, target)
        _sign_in(session, target, username, password, db)
        return session
    except Exception as exc:
        (session or sock).close()
        explained = _connection_error(exc, target, host, port)
        if explained is None:
            raise
        raise explained from None


def _connection_error(exc: Exception, target: Target, host: str, port: int) -> Optional[RedisError]:
    """What went wrong on an open connection, in words for the person who set it up. None when
    the error already says it (a refused login) or is not one of a connection."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return RedisError(
            "tls", f"The TLS certificate of {host}:{port} is not trusted, or it was issued for another name.",
        )
    if isinstance(exc, ssl.SSLError):
        return RedisError(
            "tls",
            f"{host}:{port} did not answer with TLS. Turn TLS off if this instance does not encrypt connections "
            "(ElastiCache without in-transit encryption, or Azure's non-TLS port 6379).",
        )
    if isinstance(exc, (socket.timeout, TimeoutError)):
        # A server waits in silence when the other side speaks, or does not speak, TLS.
        hint = (
            "If this instance does not encrypt connections, turn TLS off." if target.tls
            else "If this instance encrypts connections, turn TLS on."
        )
        return RedisError(
            "timeout",
            f"{host}:{port} did not answer in time. {hint} "
            "Otherwise check that Aurora can reach this host and port (firewall, security group, private network).",
        )
    if isinstance(exc, RedisError) and exc.kind == "protocol" and not target.tls:
        return RedisError("protocol", f"{exc.message}. If this instance encrypts connections, turn TLS on.")
    if isinstance(exc, OSError):
        if not target.tls:
            return RedisError(
                "network", f"{host}:{port} closed the connection. If this instance encrypts connections, turn TLS on.",
            )
        return _unreachable(host, port)
    return None


def _run(session: _Session, *args: Any) -> Any:
    """call(), with a server's refusal turned into a message that names the command."""
    words = [str(arg).upper() for arg in args[:2]]
    command = " ".join(words) if " ".join(words) in READ_COMMANDS else words[0]
    try:
        return session.call(*args)
    except _ReplyError as exc:
        raise _reply_error(exc, command) from None
    except (socket.timeout, TimeoutError):
        raise RedisError("timeout", f"Redis did not answer {command} in time") from None
    except OSError:
        raise RedisError("network", f"The connection to Redis was lost during {command}") from None


def _optional(session: _Session, *args: Any) -> Tuple[Any, Optional[str]]:
    """(reply, None), or (None, why not) when this login or this service does not offer the command."""
    try:
        return _run(session, *args), None
    except RedisError as exc:
        if exc.kind not in ("permission", "server"):
            raise
        return None, exc.message


# --- cluster nodes ----------------------------------------------------------------------------


def _parse_nodes(text: str, target: Target) -> List[Dict[str, Any]]:
    """CLUSTER NODES, one dict per node. ``address`` is what the node tool argument takes."""
    nodes = []
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) < 8:
            continue
        endpoint, _, hostname = fields[1].partition(",")
        hostname = hostname.split(",")[0]
        location = endpoint.split("@")[0]
        ip, _, port = location.rpartition(":")
        if not port.isdigit():
            continue
        flags = fields[2].split(",")
        # A node announced without an address is this one, reached at the saved endpoint.
        host = hostname or ip.strip("[]") or target.host
        nodes.append({
            "id": fields[0][:12],
            "address": f"{host}:{port}",
            "role": "primary" if "master" in flags else "replica",
            "primary_id": None if fields[3] == "-" else fields[3][:12],
            "this_node": "myself" in flags,
            "failing": any(flag in flags for flag in ("fail", "fail?", "noaddr")),
            "link": fields[7],
            "slots": _slot_count(fields[8:]),
            # The certificate is checked against the node's own name when it announces one,
            # and against the saved endpoint's name otherwise (Azure, ElastiCache wildcard).
            "_node": _Node(host=host, port=int(port), server_name=hostname or target.host),
        })
    return nodes


def _slot_count(ranges: List[str]) -> int:
    count = 0
    for item in ranges:
        if item.startswith("["):
            continue  # A slot being moved, not one this node serves.
        low, _, high = item.partition("-")
        if low.isdigit() and (not high or high.isdigit()):
            count += int(high or low) - int(low) + 1
    return count


def _public_node(node: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in node.items() if not key.startswith("_")}


def _find_node(nodes: List[Dict[str, Any]], selector: str) -> Optional[Dict[str, Any]]:
    wanted = selector.strip().lower()
    for node in nodes:
        if wanted in (node["address"].lower(), node["id"].lower()):
            return node
    return None


def _session_for(target: Target, node: Optional[str], db: int) -> _Session:
    """A connection to the saved endpoint, or to one node of its cluster. The node must be one
    the cluster itself lists: the argument never names an address to connect to."""
    if not node or not node.strip():
        return _open(target, db=db)
    first = _open(target)
    try:
        nodes = _parse_nodes(_run(first, "CLUSTER", "NODES"), target)
    except RedisError as exc:
        if exc.kind != "server":
            raise
        raise RedisError("config", "This instance is not a cluster, so it has no nodes to pick from") from None
    finally:
        first.close()
    match = _find_node(nodes, node)
    if match is None:
        known = ", ".join(n["address"] for n in nodes) or "none"
        raise RedisError("config", f"No node of this cluster is called {node.strip()}. Its nodes: {known}")
    return _open(target, node=match["_node"], db=db)


# --- what a tool reads ------------------------------------------------------------------------


def _parse_info(text: str) -> Dict[str, Dict[str, str]]:
    sections: Dict[str, Dict[str, str]] = {}
    current: Dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("#"):
            current = sections.setdefault(line.lstrip("# ").lower(), {})
        elif ":" in line:
            key, _, value = line.partition(":")
            current[key] = value
            sections.setdefault("", {})[key] = value
    return sections


def _number(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def _pick(fields: Dict[str, str], *names: str) -> Dict[str, Any]:
    """The named fields this server reports. A managed service leaves some of them out."""
    return {name: _number(fields[name]) for name in names if name in fields}


def _pairs(text: str, separator: str) -> Dict[str, Any]:
    """``keys=10,expires=2`` as a dict."""
    result = {}
    for item in text.split(separator):
        key, found, value = item.partition("=")
        if found:
            result[key] = _number(value)
    return result


def _facts(info: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    flat = info.get("", {})
    return {
        "version": flat.get("valkey_version") or flat.get("redis_version"),
        "engine": "Valkey" if "valkey_version" in flat or flat.get("server_name") == "valkey" else "Redis",
        # Azure Managed Redis calls itself standalone while it serves the cluster protocol.
        "mode": "cluster" if flat.get("cluster_enabled") == "1" else flat.get("redis_mode") or "standalone",
        "role": {"master": "primary", "slave": "replica"}.get(flat.get("role", ""), flat.get("role")),
    }


def _key_counts(session: _Session, keyspace: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    total = sum(db.get("keys", 0) for db in keyspace.values() if isinstance(db.get("keys"), int))
    if not keyspace:
        # No keys, or a server whose INFO leaves the keyspace out (Azure Managed Redis): count them.
        counted, _ = _optional(session, "DBSIZE")
        total = counted if isinstance(counted, int) else total
    return {"total": total, "by_database": keyspace}


def overview(session: _Session) -> Dict[str, Any]:
    """Health in one read: memory, clients, throughput, persistence, replication, keys, latency."""
    info = _parse_info(_run(session, "INFO"))
    flat = info.get("", {})
    memory = _pick(
        flat, "used_memory", "used_memory_human", "used_memory_rss", "used_memory_peak", "used_memory_peak_human",
        "maxmemory", "maxmemory_human", "maxmemory_policy", "mem_fragmentation_ratio", "used_memory_dataset",
        "used_memory_overhead", "mem_clients_normal",
    )
    if isinstance(memory.get("maxmemory"), int) and memory["maxmemory"] > 0 and isinstance(memory.get("used_memory"), int):
        memory["used_percent_of_maxmemory"] = round(100 * memory["used_memory"] / memory["maxmemory"], 1)
    stats = _pick(
        flat, "instantaneous_ops_per_sec", "total_commands_processed", "total_connections_received",
        "rejected_connections", "keyspace_hits", "keyspace_misses", "expired_keys", "evicted_keys",
        "evicted_clients", "instantaneous_input_kbps", "instantaneous_output_kbps", "total_error_replies",
        "latest_fork_usec", "sync_full", "sync_partial_err",
    )
    hits, misses = stats.get("keyspace_hits"), stats.get("keyspace_misses")
    if isinstance(hits, int) and isinstance(misses, int) and hits + misses:
        stats["hit_rate_percent"] = round(100 * hits / (hits + misses), 1)
    keyspace = {name: _pairs(value, ",") for name, value in info.get("keyspace", {}).items()}
    body: Dict[str, Any] = {
        **_facts(info),
        **_pick(flat, "uptime_in_seconds", "tcp_port", "run_id"),
        "memory": memory,
        "clients": _pick(
            flat, "connected_clients", "blocked_clients", "maxclients", "tracking_clients",
            "client_recent_max_input_buffer", "client_recent_max_output_buffer",
        ),
        "stats": stats,
        "persistence": _pick(
            flat, "loading", "rdb_changes_since_last_save", "rdb_last_save_time", "rdb_last_bgsave_status",
            "rdb_bgsave_in_progress", "aof_enabled", "aof_last_write_status", "aof_last_bgrewrite_status",
            "aof_rewrite_in_progress",
        ),
        "replication": {
            **_pick(
                flat, "connected_slaves", "master_host", "master_port", "master_link_status",
                "master_last_io_seconds_ago", "master_sync_in_progress", "master_repl_offset", "slave_repl_offset",
                "repl_backlog_size",
            ),
            "replicas": [_pairs(value, ",") for name, value in sorted(flat.items()) if re.fullmatch(r"slave\d+", name)],
        },
        "cpu": _pick(flat, "used_cpu_sys", "used_cpu_user"),
        "keys": _key_counts(session, keyspace),
    }
    latency, why = _optional(session, "LATENCY", "LATEST")
    if why is None:
        body["latency_spikes"] = [
            {"event": row[0], "last_at": row[1], "last_ms": row[2], "worst_ms": row[3]}
            for row in latency or [] if isinstance(row, list) and len(row) >= 4
        ]
    else:
        body["latency_spikes_unavailable"] = why
    if flat.get("cluster_enabled") == "1" or body["mode"] == "cluster":
        nodes, why = _optional(session, "CLUSTER", "NODES")
        if why is None:
            listed = [_public_node(node) for node in _parse_nodes(nodes, session.target)]
            body["cluster"] = {
                "nodes": listed,
                "note": (
                    "Everything else here describes one node only (this_node). Memory, slow commands, clients "
                    "and keys differ by node: pass node=<address> to read another."
                ),
            }
        else:
            body["cluster_nodes_unavailable"] = why
    return body


# Commands whose arguments are key names, ranges and patterns, never a value being stored.
# Their arguments are shown whole: the pattern of a slow KEYS or the range of a slow LRANGE
# is the finding. Any other command shows its first argument (the key) and how many follow.
_ARGUMENTS_SHOWN = frozenset({
    "KEYS", "SCAN", "HSCAN", "SSCAN", "ZSCAN", "GET", "MGET", "GETRANGE", "STRLEN", "EXISTS", "TYPE", "TTL", "PTTL",
    "DEL", "UNLINK", "EXPIRE", "PEXPIRE", "PERSIST", "LRANGE", "LLEN", "LINDEX", "HGETALL", "HKEYS", "HVALS", "HLEN",
    "HGET", "HMGET", "SMEMBERS", "SCARD", "SUNION", "SINTER", "SDIFF", "ZRANGE", "ZREVRANGE", "ZRANGEBYSCORE",
    "ZREVRANGEBYSCORE", "ZCARD", "ZCOUNT", "XRANGE", "XREVRANGE", "XLEN", "XREAD", "XREADGROUP", "SORT", "DBSIZE",
    "FLUSHALL", "FLUSHDB", "INFO", "CLIENT", "CLUSTER", "SLOWLOG", "MEMORY", "OBJECT", "LATENCY", "BLPOP", "BRPOP",
    "LPOP", "RPOP", "SPOP", "INCR", "DECR", "SUBSCRIBE", "PSUBSCRIBE", "EXEC", "MULTI", "PING",
})
# Commands whose first argument can be a password. Redis 7 already replaces it in the slow log.
_ARGUMENTS_HIDDEN = frozenset({"AUTH", "HELLO", "ACL", "MIGRATE"})
MAX_SLOWLOG_ENTRIES = 100
_MAX_SHOWN_ARGUMENT = 200


def _shown_command(args: List[Any]) -> str:
    words = [str(arg) for arg in args if arg is not None]
    if not words:
        return ""
    name = words[0].upper()
    if name in _ARGUMENTS_HIDDEN:
        shown, hidden = [], len(words) - 1
    elif name in _ARGUMENTS_SHOWN:
        shown, hidden = words[1:], 0
    else:
        shown, hidden = words[1:2], max(len(words) - 2, 0)
    text = " ".join([name, *(word[:_MAX_SHOWN_ARGUMENT] for word in shown)])
    return f"{text} (+{hidden} more arguments, not shown)" if hidden else text


def slowlog(session: _Session, count: int = 20) -> Dict[str, Any]:
    """The latest commands that ran longer than the server's slow threshold, slowest first."""
    count = max(1, min(int(count), MAX_SLOWLOG_ENTRIES))
    entries = []
    for row in _run(session, "SLOWLOG", "GET", count) or []:
        if not isinstance(row, list) or len(row) < 4:
            continue
        entry = {
            "at": row[1],
            "duration_ms": round(row[2] / 1000, 3) if isinstance(row[2], int) else row[2],
            "command": _shown_command(row[3] if isinstance(row[3], list) else []),
        }
        if len(row) > 5:
            entry["client"] = row[4]
            entry["client_name"] = row[5]
        entries.append(entry)
    entries.sort(key=lambda entry: entry["duration_ms"] if isinstance(entry["duration_ms"], (int, float)) else 0, reverse=True)
    return {
        "entries": entries,
        "count": len(entries),
        "note": (
            "at is a Unix time. Only commands slower than the server's slowlog-log-slower-than setting are kept "
            "(10 ms unless changed), and only the newest slowlog-max-len of them, on this node."
        ),
    }


_TOP_CLIENTS = 10


def _client_rows(text: str) -> List[Dict[str, Any]]:
    return [_pairs(line, " ") for line in (text or "").splitlines() if line.strip()]


def _counted(rows: List[Dict[str, Any]], key: Callable[[Dict[str, Any]], str]) -> List[Dict[str, Any]]:
    counts: Dict[str, int] = {}
    for row in rows:
        name = key(row)
        counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)
    return [{"name": name, "connections": number} for name, number in ranked[:_TOP_CLIENTS]]


def _client_brief(row: Dict[str, Any]) -> Dict[str, Any]:
    wanted = ("addr", "name", "user", "age", "idle", "cmd", "flags", "qbuf", "omem", "tot-mem", "db")
    return {key: row[key] for key in wanted if key in row and row[key] != ""}


def clients(session: _Session) -> Dict[str, Any]:
    """Who is connected: counts by source, name and user, and the connections that stand out."""
    rows = _client_rows(_run(session, "CLIENT", "LIST"))

    def size(row: Dict[str, Any], key: str) -> int:
        return row[key] if isinstance(row.get(key), int) else 0

    by_memory = sorted(rows, key=lambda row: size(row, "omem"), reverse=True)
    by_idle = sorted(rows, key=lambda row: size(row, "idle"), reverse=True)
    return {
        "connections": len(rows),
        "blocked": sum(1 for row in rows if "b" in str(row.get("flags", ""))),
        "by_source_address": _counted(rows, lambda row: str(row.get("addr", "")).rsplit(":", 1)[0] or "unknown"),
        "by_client_name": _counted(rows, lambda row: str(row.get("name") or "(no name)")),
        "by_user": _counted(rows, lambda row: str(row.get("user") or "default")),
        "by_last_command": _counted(rows, lambda row: str(row.get("cmd") or "unknown")),
        "largest_output_buffers": [_client_brief(row) for row in by_memory[:_TOP_CLIENTS] if size(row, "omem") > 0],
        "longest_idle": [_client_brief(row) for row in by_idle[:_TOP_CLIENTS]],
        "note": "age and idle are seconds; omem and tot-mem are bytes. Each list shows at most ten.",
    }


MAX_KEYS = 100
MAX_PATTERN_CHARS = 200
_MAX_KEY_CHARS = 200
_SCAN_COUNT = 200
# With COUNT 200 a call looks at about 5,000 keys, whatever the size of the instance.
_SCAN_ROUNDS = 25


def _scan_names(session: _Session, pattern: str, limit: int) -> Tuple[List[str], bool]:
    """Key names from a bounded number of SCAN rounds, and whether the scan reached its end."""
    names: List[str] = []
    cursor = "0"
    for _ in range(_SCAN_ROUNDS):
        reply = _run(session, "SCAN", cursor, "MATCH", pattern, "COUNT", _SCAN_COUNT)
        cursor = str(reply[0])
        names.extend(name for name in dict.fromkeys(reply[1] or []) if name not in names)
        if cursor == "0":
            return names, True
        if len(names) >= limit:
            break
    return names, False


def _described(fetch: Callable[..., Any], name: str) -> Dict[str, Any]:
    """One key's type, time to live and size."""
    kind = fetch("TYPE", name)
    entry: Dict[str, Any] = {"key": name[:_MAX_KEY_CHARS] + ("…" if len(name) > _MAX_KEY_CHARS else ""), "type": kind}
    ttl = fetch("TTL", name)
    if isinstance(ttl, int) and ttl != -2:
        entry["expires_in_seconds"] = None if ttl == -1 else ttl
    size = fetch("MEMORY", "USAGE", name)
    if isinstance(size, int):
        entry["bytes"] = size
    length = fetch(_LENGTH_COMMANDS[kind], name) if kind in _LENGTH_COMMANDS else None
    if isinstance(length, int):
        entry["length"] = length
    return entry


def scan_keys(session: _Session, pattern: str = "*", limit: int = 20) -> Dict[str, Any]:
    """A bounded sample of key names with each key's type, time to live and size. Never a value.

    SCAN is used, never KEYS: it reads a little at a time, so it does not hold the server.
    """
    pattern = pattern if isinstance(pattern, str) and pattern else "*"
    if len(pattern) > MAX_PATTERN_CHARS or any(ord(ch) < 32 for ch in pattern):
        raise RedisError("config", f"The pattern must be at most {MAX_PATTERN_CHARS} characters, on one line")
    limit = max(1, min(int(limit), MAX_KEYS))
    names, complete = _scan_names(session, pattern, limit)
    total, _why = _optional(session, "DBSIZE")
    unavailable: Dict[str, str] = {}

    def fetch(*args: Any) -> Any:
        command = " ".join(str(arg) for arg in args[:-1])
        if command in unavailable:
            return None
        value, why = _optional(session, *args)
        if why is not None:
            unavailable[command] = why
        return value

    keys = [_described(fetch, name) for name in names[:limit]]
    keys.sort(key=lambda entry: entry.get("bytes", 0), reverse=True)
    body: Dict[str, Any] = {
        "pattern": pattern,
        "keys": keys,
        "count": len(keys),
        "keys_in_database": total,
        "complete": complete and len(names) <= limit,
    }
    if not body["complete"]:
        body["note"] = (
            "A sample, not every matching key: the scan stops after a bounded number of keys so it cannot load "
            "the server. Narrow the pattern to see others. Sizes are compared within this sample only."
        )
    if unavailable:
        body["not_available"] = unavailable
    return body


OPERATIONS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "overview": overview,
    "slowlog": slowlog,
    "clients": clients,
    "scan_keys": scan_keys,
}


def read(target: Target, operation: str, *, node: Optional[str] = None, db: int = 0, **arguments: Any) -> Dict[str, Any]:
    """Run one named operation on its own connection and close it."""
    session = _session_for(target, node, db)
    try:
        body = OPERATIONS[operation](session, **arguments)
        if operation != "overview":
            _name_node(session, body)
        return body
    finally:
        session.close()


def _name_node(session: _Session, body: Dict[str, Any]) -> None:
    """On a cluster, say which node this answer came from. A cluster's endpoint hands each new
    connection to any node (ElastiCache's did: a primary, then a replica), so without this two
    reads in a row describe two nodes and neither says so."""
    text, why = _optional(session, "CLUSTER", "NODES")
    if why is not None:
        return
    nodes = _parse_nodes(text, session.target)
    this = next((node for node in nodes if node["this_node"]), None)
    if this is None:
        return
    body["cluster_node"] = {
        "address": this["address"],
        "role": this["role"],
        "note": (
            f"This covers one node of a cluster of {len(nodes)}, not the cluster. Without node= the endpoint "
            "picks the node, and it can be another one on the next call: pass node=<address> from "
            "redis_overview's cluster.nodes to choose."
        ),
    }


# --- checking a login -------------------------------------------------------------------------


def _write_access(session: _Session) -> str:
    """Whether this login may change data, found out without changing any.

    A command sent after MULTI is checked against the login's permissions and then held, not
    run. So a DEL of a key that does not exist is offered: Redis answers NOPERM when the login
    cannot write, and QUEUED when it can. DISCARD then drops it, and so does the end of the
    connection, which the caller closes either way. Nothing is ever executed.
    """
    try:
        session.send("MULTI")
    except (_ReplyError, OSError):
        return LOGIN_UNKNOWN
    try:
        session.send("DEL", f"aurora:write-check:{uuid.uuid4().hex}")
        return LOGIN_CAN_WRITE
    except _ReplyError as exc:
        if exc.code == "NOPERM":
            # Refused for the key, not for the command: this login may write to other keys.
            return LOGIN_UNKNOWN if "key" in exc.text.lower() and "command" not in exc.text.lower() else LOGIN_READ_ONLY
        # Refused for another reason (a replica, a slot on another node) after the permission check passed.
        return LOGIN_CAN_WRITE if exc.code in ("READONLY", "MOVED", "ASK") else LOGIN_UNKNOWN
    except OSError:
        return LOGIN_UNKNOWN
    finally:
        try:
            session.send("DISCARD")
        except (_ReplyError, OSError, RedisError):
            pass  # The connection is closed next, which discards it as well.


def probe(target: Target) -> Dict[str, Any]:
    """Sign in, and say what the server is and whether this login can write. Raises RedisError
    when Aurora could not use this login at all."""
    session = _open(target)
    try:
        _run(session, "PING")
        facts = _facts(_parse_info(_run(session, "INFO")))
        facts["login_access"] = _write_access(session)
        return facts
    finally:
        session.close()


def ping(target: Target, timeout: float) -> None:
    """Raises RedisError unless the instance answers."""
    session = _open(target, timeout=timeout)
    try:
        _run(session, "PING")
    finally:
        session.close()
