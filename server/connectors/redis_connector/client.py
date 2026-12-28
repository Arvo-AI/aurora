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
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
import uuid
from dataclasses import dataclass, fields
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from utils.web.outbound import allowed_private_host, checked_addresses

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5
READ_TIMEOUT_SECONDS = 10
# The longest one call may take from its first connection to its last reply, however the
# server answers: one that sends a byte now and then cannot hold a worker past it.
CALL_TIMEOUT_SECONDS = 30
PROBE_TIMEOUT_SECONDS = 15
_OWN_REDIS_TIMEOUT_SECONDS = 2
# CLIENT LIST on a server with thousands of connections is a few megabytes.
MAX_REPLY_BYTES = 8 * 1024 * 1024
# A reply is also bounded in how many values it holds and how deep they nest: a few bytes
# can stand for an empty list, so bytes alone do not bound what parsing one costs.
MAX_REPLY_ITEMS = 20_000
_MAX_REPLY_DEPTH = 8

AUTH_PASSWORD = "password"
AUTH_ENTRA = "entra"

# Everything a tool can send. AUTH and SELECT are sent while signing in, and the
# write check (below) sends MULTI, a few writes that are never executed, and DISCARD.
# READONLY changes nothing on the server: it lets this connection read keys on a cluster replica.
READ_COMMANDS = frozenset({
    "PING", "INFO", "DBSIZE", "SCAN", "TYPE", "TTL", "READONLY",
    "STRLEN", "LLEN", "SCARD", "ZCARD", "HLEN", "XLEN",
    "MEMORY USAGE", "SLOWLOG GET", "LATENCY LATEST", "CLIENT LIST", "CLUSTER NODES",
})

# What the login needs, as a Redis ACL rule. The page shows it for the admin to copy.
# No command here returns a value, so a login limited to it cannot read one either.
ACL_RULES = (
    "~* -@all +ping +info +dbsize +scan +type +ttl +strlen +llen +scard +zcard +hlen +xlen "
    "+memory|usage +slowlog|get +latency|latest +client|list +cluster|nodes +readonly +select +multi +discard"
)

LOGIN_READ_ONLY = "read_only"
LOGIN_CAN_WRITE = "can_write"
LOGIN_UNKNOWN = "unknown"

_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
_ENTRA_SCOPE = "https://redis.azure.com/.default"
_ENTRA_CODE = re.compile(r"AADSTS\d+")
_LENGTH_COMMANDS = {"string": "STRLEN", "list": "LLEN", "set": "SCARD", "zset": "ZCARD", "hash": "HLEN", "stream": "XLEN"}


def _printable(value: Any) -> Any:
    """Text as it can be shown: bytes that were not UTF-8 (kept so a key name can be sent
    back as it was read) are written out as escapes."""
    if isinstance(value, str):
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    if isinstance(value, list):
        return [_printable(item) for item in value]
    if isinstance(value, dict):
        return {_printable(key): _printable(item) for key, item in value.items()}
    return value


class RedisError(Exception):
    """A failure with a message that is safe to show: it never holds a password or a token."""

    def __init__(self, kind: str, message: str):
        message = _printable(message)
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
        """From a stored record or a checked form: both hold these fields under these names."""
        return cls(**{field.name: record[field.name] for field in fields(cls) if record.get(field.name) is not None})


@dataclass(frozen=True)
class _Node:
    """One node of a cluster: where to connect, and the name its certificate must carry."""

    host: str
    port: int
    server_name: str


def valid_host(host: str) -> bool:
    if _HOST.match(host or ""):
        return True
    try:
        ipaddress.ip_address(host)  # An IPv6 address, which the pattern's characters leave out.
    except ValueError:
        return False
    return True


def valid_tenant(tenant: str) -> bool:
    return bool(_TENANT.match(tenant or ""))


# --- the protocol -----------------------------------------------------------------------------


class _Session:
    """One connection. Replies are RESP2, which is what a server speaks until asked otherwise."""

    def __init__(self, sock: socket.socket, target: "Target", deadline: float):
        self._sock = sock
        self.target = target
        self._deadline = deadline
        self._buffer = bytearray()
        self._at = 0
        self._read = 0
        self._items = 0

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass  # Nothing is kept on this connection: a failed close loses nothing.

    def call(self, *args: Any) -> Any:
        """Send one of READ_COMMANDS and return its reply."""
        reply = self.call_each([args])[0]
        if isinstance(reply, _ReplyError):
            raise reply
        return reply

    def call_each(self, commands: List[Tuple[Any, ...]]) -> List[Any]:
        """Send several of READ_COMMANDS together. One reply each, a refusal as a _ReplyError."""
        for args in commands:
            name = str(args[0]).upper()
            two_words = f"{name} {str(args[1]).upper()}" if len(args) > 1 else name
            if name not in READ_COMMANDS and two_words not in READ_COMMANDS:
                raise RedisError("refused", f"{name} is not a command Aurora sends to Redis")
        return self._exchange(commands)

    def send(self, *args: Any) -> Any:
        """Send a command as written. Only for this module: tools go through call()."""
        reply = self._exchange([args])[0]
        if isinstance(reply, _ReplyError):
            raise reply
        return reply

    def _exchange(self, commands: List[Tuple[Any, ...]]) -> List[Any]:
        parts = []
        for args in commands:
            parts.append(b"*%d\r\n" % len(args))
            for arg in args:
                data = arg if isinstance(arg, bytes) else str(arg).encode("utf-8", "surrogateescape")
                parts.append(b"$%d\r\n%s\r\n" % (len(data), data))
        self._wait()
        self._sock.sendall(b"".join(parts))
        replies = []
        for _ in commands:
            self._read = self._items = 0
            replies.append(self._reply(0))
        return replies

    def _wait(self) -> None:
        """Give the next send or receive what is left of the call's time, and no more."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self._sock.settimeout(min(READ_TIMEOUT_SECONDS, left))

    def _fill(self) -> None:
        # One recv at a time, each under the deadline: a buffered reader would wait again
        # for every piece of a reply that arrives in pieces.
        self._wait()
        chunk = self._sock.recv(65536)
        if not chunk:
            raise RedisError("protocol", "The server closed the connection or did not answer as Redis")
        self._buffer += chunk

    def _take(self, size: int) -> bytes:
        """The next ``size`` bytes of the reply, less the line end they finish with."""
        self._read += size
        if self._read > MAX_REPLY_BYTES:
            raise RedisError("too_large", "The reply was too large to read")
        while len(self._buffer) - self._at < size:
            self._fill()
        data = bytes(self._buffer[self._at:self._at + size - 2])
        self._at += size
        if self._at == len(self._buffer) or self._at > 1 << 20:
            del self._buffer[:self._at]
            self._at = 0
        return data

    def _line(self) -> bytes:
        end = self._buffer.find(b"\r\n", self._at)
        while end < 0:
            if len(self._buffer) - self._at > MAX_REPLY_BYTES:
                raise RedisError("too_large", "The reply was too large to read")
            searched = max(self._at, len(self._buffer) - 1)
            self._fill()
            end = self._buffer.find(b"\r\n", searched)
        return self._take(end + 2 - self._at)

    def _reply(self, depth: int) -> Any:
        self._items += 1
        if self._items > MAX_REPLY_ITEMS or depth > _MAX_REPLY_DEPTH:
            raise RedisError("too_large", "The reply held too many values to read")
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
                return None if size < 0 else _text(self._take(size + 2))
            if kind == b"*":
                size = int(rest)
                return None if size < 0 else [self._reply(depth + 1) for _ in range(size)]
        except ValueError:
            pass  # Not a number where the protocol has one: reported below.
        raise RedisError("protocol", "The server did not answer as Redis")


def _text(raw: bytes) -> str:
    # A key name need not be text. Bytes that are not UTF-8 are kept in a form send() turns
    # back into the same bytes, so the key can be asked about; _printable writes them out.
    return raw.decode("utf-8", "surrogateescape")


# --- signing in -------------------------------------------------------------------------------


def _left(deadline: float) -> float:
    """Seconds until the call must be over. Raises once there are none."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _entra_login(target: Target, deadline: float) -> Tuple[str, str]:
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
            timeout=min(READ_TIMEOUT_SECONDS, _left(deadline)),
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


def _sign_in(session: _Session, target: Target, username: str, password: str, db: int) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in username + password):
        # Each line of one would reach whatever listens at the address as a line of its own,
        # and a service that is not Redis may take a line for a command.
        raise RedisError("config", "The user name or password contains a line break or a control character")
    if password:
        try:
            session.send("AUTH", *([username] if username else []), password)
        except _ReplyError as exc:
            raise _auth_error(exc, target, username) from None
    if db:
        try:
            session.send("SELECT", int(db))
        except _ReplyError as exc:
            # Only a reply about the number says so: a cluster has database 0 alone. Any other
            # (no permission, a server at its connection limit) is reported as what it is.
            if "db index" in exc.text.lower() or "cluster mode" in exc.text.lower():
                raise RedisError("config", f"This instance has no database {int(db)}") from None
            raise _reply_error(exc, "SELECT") from None


def _auth_error(exc: _ReplyError, target: Target, username: str) -> RedisError:
    text = exc.text.lower()
    if "max number of clients" in text:
        return _reply_error(exc, "AUTH")
    if "without any password configured" in text or "no password is set" in text:
        return RedisError("auth", "This instance has no password. Leave the user name and password blank.")
    if target.auth == AUTH_ENTRA:
        return RedisError(
            "auth",
            "Microsoft Entra signed the service principal in, but this Redis instance refused it. In the Azure "
            f"portal, add the service principal with object ID {username} as a Redis user of this instance.",
        )
    return RedisError("auth", "Redis rejected the user name or password")


def _about_one_key(exc: _ReplyError) -> bool:
    """A refusal that says nothing about the command for other keys: the key's slot is moving
    or elsewhere, its type changed, or the login's key pattern leaves this key out."""
    text = exc.text.lower().rstrip()
    return exc.code in ("MOVED", "ASK", "TRYAGAIN", "WRONGTYPE") or (
        exc.code == "NOPERM" and (text.endswith(" key") or "keys used as arguments" in text)
    )


def _reply_error(exc: _ReplyError, command: str) -> RedisError:
    if "max number of clients" in exc.text.lower():
        # Said to a new connection in place of any reply, so it arrives as the answer to
        # whatever is sent first.
        return RedisError("server", "Redis is at its connection limit (maxclients) and refused a new connection")
    if exc.code == "NOAUTH":
        return RedisError("auth", "This instance needs a password")
    if _about_one_key(exc):
        return RedisError("key", f"{command} was refused for this key: {exc.text[:200]}")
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
        addresses = checked_addresses(
            host, int(port), any_address=allowed_private_host(target.host) or allowed_private_host(host),
        )
    except requests.exceptions.InvalidURL:
        raise RedisError(
            "network",
            f"Aurora cannot connect to {host}: it does not resolve, or it resolves to a loopback, link-local or "
            "reserved address, or to a private one this Aurora server is not allowed to reach.",
        ) from None
    return addresses


def _own_ids() -> set:
    """What tells the Redis Aurora itself runs on: its run id, and its replication id, which
    its replicas carry too. Asked each time: both change when that server restarts. When they
    cannot be asked the connection is refused, not let through."""
    import redis

    from utils.cache.redis_client import get_redis_ssl_kwargs

    try:
        # A connection of its own, with a deadline: the shared client has none, and a read
        # must not wait on Aurora's Redis longer than on the instance it was asked about.
        own = redis.from_url(
            os.getenv("REDIS_URL", "redis://redis:6379/0"), socket_connect_timeout=_OWN_REDIS_TIMEOUT_SECONDS,
            socket_timeout=_OWN_REDIS_TIMEOUT_SECONDS, **get_redis_ssl_kwargs(),
        )
        try:
            info = own.info()
        finally:
            own.close()
    except Exception:
        info = {}
    if not info.get("run_id"):
        raise RedisError(
            "server",
            "Aurora could not check that this is not the Redis it runs on, because its own Redis did not answer. "
            "Try again.",
        )
    return {str(info[key]) for key in ("run_id", "master_replid") if info.get(key)}


def _refuse_own_redis(session: _Session, host: str, port: int) -> None:
    """Aurora's own Redis holds every organization's sessions and task state, and where private
    targets are allowed an admin could name it, or a replica of it, as an instance. It is known
    by its ids, not by its address: the same server answers on a published port of the host and
    under other names, and a replica has an address of its own."""
    try:
        info = str(session.call("INFO"))
    except _ReplyError as exc:
        # A login that may not read INFO, or has not signed in, is not Aurora's own Redis.
        # Any other refusal is the first thing this server said, and is the news.
        if exc.code in ("NOPERM", "NOAUTH"):
            return
        raise _reply_error(exc, "INFO") from None
    found = set(re.findall(r"^(?:run_id|master_replid):(\w+)", info, re.MULTILINE))
    if found and found & _own_ids():
        raise RedisError(
            "network",
            f"{host}:{port} is the Redis that Aurora itself runs on, or a replica of it. It cannot be connected here.",
        )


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


def _open(
    target: Target, *, node: Optional[_Node] = None, db: int = 0, deadline: Optional[float] = None,
) -> _Session:
    """Connect and sign in. Everything from here to the caller's last reply ends by ``deadline``."""
    deadline = time.monotonic() + CALL_TIMEOUT_SECONDS if deadline is None else deadline
    host, port, server_name = (node.host, node.port, node.server_name) if node else (target.host, target.port, target.host)
    opened: Any = None
    try:
        username, password = _entra_login(target, deadline) if target.auth == AUTH_ENTRA else (target.username, target.password)
        for address in _addresses(target, host, port):
            wait = min(CONNECT_TIMEOUT_SECONDS, _left(deadline))
            try:
                opened = socket.create_connection((address, int(port)), timeout=wait)
                break
            except OSError:
                continue
        if opened is None:
            raise _unreachable(host, port)
        if target.tls:
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            # The handshake as a whole gets the time the socket has here.
            opened.settimeout(min(CONNECT_TIMEOUT_SECONDS, _left(deadline)))
            opened = context.wrap_socket(opened, server_hostname=server_name)
        opened = _Session(opened, target, deadline)
        _sign_in(opened, target, username, password, db)
        _refuse_own_redis(opened, host, port)
        return opened
    except Exception as exc:
        if opened is not None:
            opened.close()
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
    if target.tls and isinstance(exc, (ssl.SSLEOFError, ConnectionError)):
        # A server at maxclients drops a TLS connection before it can say why.
        return RedisError(
            "network",
            f"{host}:{port} closed the connection while TLS was being set up. It may be at its connection limit "
            "(maxclients), or it may not use TLS on this port.",
        )
    if isinstance(exc, ssl.SSLError):
        return RedisError(
            "tls",
            f"{host}:{port} did not answer with TLS. Turn TLS off if this instance does not encrypt connections "
            "(ElastiCache without in-transit encryption, or Azure's non-TLS port 6379).",
        )
    if isinstance(exc, TimeoutError):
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


def _run_each(session: _Session, commands: List[Tuple[Any, ...]]) -> List[Any]:
    """call_each(), with each refusal turned into the RedisError that names its command."""
    def named(args: Tuple[Any, ...]) -> str:
        words = [str(arg).upper() for arg in args[:2]]
        return " ".join(words) if " ".join(words) in READ_COMMANDS else words[0]

    try:
        replies = session.call_each(commands)
    except TimeoutError:
        raise RedisError("timeout", f"Redis did not answer {named(commands[0])} in time") from None
    except OSError:
        raise RedisError("network", f"The connection to Redis was lost during {named(commands[0])}") from None
    return [
        _reply_error(reply, named(args)) if isinstance(reply, _ReplyError) else reply
        for args, reply in zip(commands, replies)
    ]


def _run(session: _Session, *args: Any) -> Any:
    """One command's reply. A refusal is raised as a message that names the command."""
    reply = _run_each(session, [args])[0]
    if isinstance(reply, RedisError):
        raise reply
    return reply


def _optional(session: _Session, *args: Any) -> Tuple[Any, Optional[str]]:
    """(reply, None), or (None, why not) when this login or this service does not offer the command."""
    try:
        return _run(session, *args), None
    except RedisError as exc:
        if exc.kind not in ("permission", "server"):
            raise
        return None, exc.message


# --- cluster nodes ----------------------------------------------------------------------------

_MAX_NODES = 2_000
_MAX_INFO_LINES = 5_000


def _split(text: Any, separator: str, most: int) -> List[str]:
    """At most ``most`` pieces of a reply's text. What a server sends is cut before it is
    turned into rows: a reply of eight megabytes can hold millions of them."""
    return (text if isinstance(text, str) else "").split(separator, most)[:most]


def _parse_nodes(text: str, target: Target) -> List[Dict[str, Any]]:
    """CLUSTER NODES, one dict per node. ``address`` is what the node tool argument takes."""
    nodes = []
    for line in _split(text, "\n", _MAX_NODES):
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


def _session_for(target: Target, node: Optional[str], db: int, deadline: float) -> _Session:
    """A connection to the saved endpoint, or to one node of its cluster. The node must be one
    the cluster itself lists: the argument never names an address to connect to."""
    if not node or not node.strip():
        return _open(target, db=db, deadline=deadline)
    first = _open(target, deadline=deadline)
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
    return _open(target, node=match["_node"], db=db, deadline=deadline)


# --- what a tool reads ------------------------------------------------------------------------


def _parse_info(text: str) -> Dict[str, Dict[str, str]]:
    sections: Dict[str, Dict[str, str]] = {}
    current: Dict[str, str] = {}
    for line in _split(text, "\n", _MAX_INFO_LINES):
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
    stats["note"] = (
        "These totals count from when the server started (uptime_in_seconds ago). A total above 0 is not by "
        "itself a problem happening now: stats_increase says how much each grew during this read."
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
    # Last, so that a command refused above does not count as an error reply here.
    body["stats_increase"] = _increase(session)
    return body


# Totals that mean trouble while they rise, and say nothing once they have stopped.
_RISING = (
    "rejected_connections", "evicted_keys", "evicted_clients", "expired_keys", "keyspace_misses",
    "total_error_replies", "total_connections_received", "sync_full", "sync_partial_err",
)
_SAMPLE_SECONDS = 1


def _increase(session: _Session) -> Dict[str, Any]:
    """How much each running total grew while this read waited a moment: what is happening now."""
    def totals() -> Dict[str, Any]:
        return _pick(_parse_info(_run(session, "INFO", "stats")).get("", {}), *_RISING)

    before, started = totals(), time.monotonic()
    time.sleep(_SAMPLE_SECONDS)
    after, seconds = totals(), time.monotonic() - started
    grown = {
        name: after[name] - before[name]
        for name in _RISING if isinstance(before.get(name), int) and isinstance(after.get(name), int)
    }
    return {"over_seconds": round(seconds, 1), **grown}


# Commands whose arguments are key names, positions, counts and patterns, never something
# stored: not a value, and not a hash field, a set or sorted-set member or a score either.
# Their arguments are shown whole: the pattern of a slow KEYS or the range of a slow LRANGE
# is the finding. A command in _KEY_FIRST shows its first argument, the key, and how many
# follow. Any other command shows no argument: it may be a script, a message or a password.
_ARGUMENTS_SHOWN = frozenset({
    "KEYS", "SCAN", "GET", "MGET", "GETRANGE", "STRLEN", "EXISTS", "TYPE", "TTL", "PTTL",
    "DEL", "UNLINK", "EXPIRE", "PEXPIRE", "PERSIST", "LRANGE", "LLEN", "LINDEX", "HGETALL", "HKEYS", "HVALS", "HLEN",
    "SMEMBERS", "SCARD", "SUNION", "SINTER", "SDIFF", "ZCARD", "XRANGE", "XREVRANGE", "XLEN", "XREAD", "XREADGROUP",
    "DBSIZE", "FLUSHALL", "FLUSHDB", "INFO", "CLIENT", "CLUSTER", "SLOWLOG", "MEMORY", "OBJECT", "LATENCY", "BLPOP", "BRPOP",
    "LPOP", "RPOP", "SPOP", "INCR", "DECR", "SUBSCRIBE", "PSUBSCRIBE", "EXEC", "MULTI",
})
_KEY_FIRST = frozenset({
    "SET", "SETEX", "PSETEX", "SETNX", "SETRANGE", "APPEND", "GETSET", "GETDEL", "GETEX", "INCRBY", "DECRBY",
    "INCRBYFLOAT", "HSET", "HMSET", "HSETNX", "HDEL", "HINCRBY", "HINCRBYFLOAT", "HEXISTS", "HSTRLEN",
    "HGET", "HMGET", "HSCAN", "SSCAN", "ZSCAN", "SORT",
    "LPUSH", "RPUSH", "LPUSHX", "RPUSHX", "LSET", "LREM", "LTRIM", "LINSERT", "LPOS",
    "SADD", "SREM", "SISMEMBER", "SMISMEMBER", "ZADD", "ZREM", "ZINCRBY", "ZSCORE", "ZRANK", "ZREVRANK",
    "ZRANGE", "ZREVRANGE", "ZRANGEBYSCORE", "ZREVRANGEBYSCORE", "ZRANGEBYLEX", "ZREVRANGEBYLEX", "ZCOUNT", "ZLEXCOUNT",
    "ZREMRANGEBYSCORE", "ZREMRANGEBYRANK", "ZPOPMIN", "ZPOPMAX", "XADD", "XTRIM", "XDEL", "XACK",
    "PFADD", "SETBIT", "GETBIT", "BITCOUNT", "EXPIREAT", "PEXPIREAT", "DUMP", "RESTORE",
})
MAX_SLOWLOG_ENTRIES = 100
_DROPPED_ARGUMENTS = re.compile(r"\.\.\. \((\d+) more arguments\)")
_MAX_SHOWN_ARGUMENT = 200


def _shown_command(args: List[Any]) -> str:
    words = [str(arg) for arg in args if arg is not None]
    if not words:
        return ""
    # Redis keeps 32 arguments of an entry and writes the rest as a count in the last one.
    dropped = _DROPPED_ARGUMENTS.fullmatch(words[-1]) if len(words) > 1 else None
    more = int(dropped.group(1)) if dropped else 0
    words = words[:-1] if dropped else words
    name = words[0].upper()
    if name in _ARGUMENTS_SHOWN:
        shown, hidden = words[1:], more
    elif name in _KEY_FIRST:
        shown, hidden = words[1:2], max(len(words) - 2, 0) + more
    else:
        shown, hidden = [], len(words) - 1 + more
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
# CLIENT LIST is about 300 bytes a connection: above this it would pass MAX_REPLY_BYTES.
_MAX_LISTED_CLIENTS = 20000


# What a connection is called is text even when it is all digits: "001" and "1" are two clients.
_CLIENT_TEXT_FIELDS = ("name", "user", "addr", "laddr", "cmd", "flags", "lib-name", "lib-ver")


def _client_rows(text: str) -> List[Dict[str, Any]]:
    rows = []
    for line in _split(text, "\n", _MAX_LISTED_CLIENTS + 1_000):
        if not line.strip():
            continue
        pairs = (item.partition("=") for item in _split(line.strip(), " ", 200))
        rows.append({key: value if key in _CLIENT_TEXT_FIELDS else _number(value) for key, found, value in pairs if found})
    return rows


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
    counts = _pick(_parse_info(_run(session, "INFO", "clients")).get("", {}), "connected_clients", "blocked_clients")
    connected = counts.get("connected_clients")
    if isinstance(connected, int) and connected > _MAX_LISTED_CLIENTS:
        return {
            "connections": connected,
            "blocked": counts.get("blocked_clients"),
            "note": (
                f"More than {_MAX_LISTED_CLIENTS} connections: too many to list, so only the counts are here. "
                "A count this high usually means clients open connections and do not close or reuse them."
            ),
        }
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
_SCAN_COUNT = 1_000
# With COUNT 1000 a call looks at about 50,000 keys, whatever the size of the instance.
_SCAN_ROUNDS = 50
# How many keys are asked about in one exchange.
_BATCH = 1_000


def _scan_names(session: _Session, pattern: str, cursor: str) -> Tuple[List[str], str, int]:
    """Key names from a bounded number of SCAN rounds, the cursor the scan stopped at ("0" at
    its end) and how many rounds ran. A call goes on past the number of keys it will show:
    the largest key is as likely in the last round as in the first."""
    names: Dict[str, None] = {}
    for rounds in range(1, _SCAN_ROUNDS + 1):
        reply = _run(session, "SCAN", cursor, "MATCH", pattern, "COUNT", _SCAN_COUNT)
        if not (isinstance(reply, list) and len(reply) == 2 and isinstance(reply[1], list)):
            raise RedisError("protocol", "The server did not answer SCAN as Redis does")
        cursor = str(reply[0])
        names.update(dict.fromkeys(name for name in reply[1] if isinstance(name, str)))
        if cursor == "0" or len(names) >= _SCAN_ROUNDS * _SCAN_COUNT:
            break
    return list(names), cursor, rounds


def _key_facts(session: _Session, unavailable: Dict[str, str], command: Tuple[str, ...], names: List[str]) -> Dict[str, Any]:
    """One fact about each key, None where it could not be read. The keys are asked about
    together, after the first alone: a command this login or service does not offer is then
    refused once and noted in ``unavailable``. A refusal about one key costs that key's answer only."""
    title = " ".join(command)
    facts: Dict[str, Any] = dict.fromkeys(names)
    done = 0
    while done < len(names) and title not in unavailable:
        batch = names[done:done + (_BATCH if done else 1)]
        done += len(batch)
        for name, reply in zip(batch, _run_each(session, [(*command, name) for name in batch])):
            if not isinstance(reply, RedisError):
                facts[name] = reply
            elif reply.kind in ("permission", "server"):
                unavailable[title] = reply.message
            elif reply.kind != "key":
                raise reply
    return facts


def _described(name: str, kind: Any, ttl: Any, size: Any, length: Any) -> Dict[str, Any]:
    """One key's type, time to live and size."""
    entry: Dict[str, Any] = {"key": name[:_MAX_KEY_CHARS] + ("…" if len(name) > _MAX_KEY_CHARS else ""), "type": kind}
    if kind is None:
        entry["note"] = "Could not be read: this login may not read this key, the key is moving, or TYPE is not available."
    if isinstance(ttl, int) and ttl != -2:
        entry["expires_in_seconds"] = None if ttl == -1 else ttl
    if isinstance(size, int):
        entry["bytes"] = size
    if isinstance(length, int):
        entry["length"] = length
    return entry


def _scan_arguments(pattern: Any, cursor: Any) -> Tuple[str, str]:
    cursor = str(cursor or "0").strip()
    if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 20:
        raise RedisError("config", "The cursor must be the next_cursor of an earlier redis_scan_keys result")
    pattern = pattern if isinstance(pattern, str) and pattern else "*"
    if len(pattern) > MAX_PATTERN_CHARS or any(ord(ch) < 32 for ch in pattern):
        raise RedisError("config", f"The pattern must be at most {MAX_PATTERN_CHARS} characters, on one line")
    return pattern, cursor


def scan_keys(session: _Session, pattern: str = "*", limit: int = 20, cursor: str = "0") -> Dict[str, Any]:
    """A bounded sample of key names with each key's type, time to live and size. Never a value.

    SCAN is used, never KEYS: it reads a little at a time, so it does not hold the server.
    Redis applies the pattern to the keys a round picked, so on a large instance one call
    reaches a part of the keyspace whatever the pattern: ``cursor`` goes on from where a
    call stopped.
    """
    pattern, cursor = _scan_arguments(pattern, cursor)
    limit = max(1, min(int(limit), MAX_KEYS))
    # A cluster replica answers SCAN but redirects a command that names a key, until the
    # connection says it only reads. Anywhere else the command is refused, which changes nothing.
    _optional(session, "READONLY")
    started_at = cursor
    names, cursor, rounds = _scan_names(session, pattern, cursor)
    total, _why = _optional(session, "DBSIZE")
    unavailable: Dict[str, str] = {}
    # Every name seen is weighed and the largest are described: the cursor has moved past
    # them all, so a key left out here is one no later call comes back to.
    sizes = _key_facts(session, unavailable, ("MEMORY", "USAGE"), names)
    measured = not names or any(isinstance(size, int) for size in sizes.values())
    left_out = len(names) - limit
    shown = sorted(names, key=lambda name: sizes[name] if isinstance(sizes[name], int) else 0, reverse=True)[:limit]
    kinds = _key_facts(session, unavailable, ("TYPE",), shown)
    ttls = _key_facts(session, unavailable, ("TTL",), shown)
    lengths: Dict[str, Any] = {}
    for kind, command in _LENGTH_COMMANDS.items():
        lengths.update(_key_facts(session, unavailable, (command,), [name for name in shown if kinds[name] == kind]))
    keys = [_described(name, kinds[name], ttls[name], sizes[name], lengths.get(name)) for name in shown]
    body: Dict[str, Any] = {
        "pattern": pattern,
        "keys": keys,
        "count": len(keys),
        "keys_in_database": total,
        "complete": cursor == "0" and started_at == "0" and len(names) <= limit,
    }
    if left_out > 0:
        body["smaller_keys_not_shown" if measured else "keys_not_shown"] = left_out
    if cursor != "0":
        body["next_cursor"] = cursor
    if not body["complete"]:
        looked_at = min(rounds * _SCAN_COUNT, total) if isinstance(total, int) else rounds * _SCAN_COUNT
        body["note"] = _scan_note(looked_at, cursor, started_at == "0", left_out, measured)
    if unavailable:
        body["not_available"] = unavailable
    return body


def _scan_note(looked_at: int, cursor: str, from_start: bool, left_out: int, measured: bool) -> str:
    if cursor != "0":
        note = (
            f"Not every key: this call looked at about {looked_at}. Pass cursor={cursor} (same instance, node, db "
            "and pattern) to go on from there. A narrower pattern does not reach further: Redis applies it to the "
            "keys each call looks at. "
        )
    elif from_start:
        note = "This call looked at every key in the database. "
    else:
        note = f"This call looked at about {looked_at} keys and reached the end of the keyspace. "
    if not measured:
        return note + (
            "Sizes could not be read, so the keys shown are the first the scan returned, "
            f"not the largest, and {max(left_out, 0)} more matching keys were seen and are not shown."
        )
    if left_out > 0:
        note += f"{left_out} more matching keys were seen; the largest are the ones shown. "
    return note + ("" if cursor == "0" and from_start else "Sizes are compared among the keys this call looked at only.")


OPERATIONS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "overview": overview,
    "slowlog": slowlog,
    "clients": clients,
    "scan_keys": scan_keys,
}


def read(target: Target, operation: str, *, node: Optional[str] = None, db: int = 0, **arguments: Any) -> Dict[str, Any]:
    """Run one named operation on its own connection and close it."""
    session = _session_for(target, node, db, time.monotonic() + CALL_TIMEOUT_SECONDS)
    try:
        body = OPERATIONS[operation](session, **arguments)
        if operation != "overview":
            _name_node(session, body)
        return _printable(body)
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
    run. So one write of each kind is offered, on a key that does not exist: Redis answers
    NOPERM to one the login may not send, and QUEUED to one it may. DISCARD then drops them,
    and so does the end of the connection, which the caller closes either way. Nothing is
    ever executed: a server that answers a write with anything but QUEUED or a refusal is
    not holding it, and is offered no more. A login is called read-only when every one of
    them was refused.
    """
    try:
        session.send("MULTI")
    except (_ReplyError, OSError):
        return LOGIN_UNKNOWN
    key = f"aurora:write-check:{uuid.uuid4().hex}"
    try:
        answers = {_offer(session, *(key if word is _KEY else word for word in command)) for command in _WRITE_CHECKS}
    except (OSError, RedisError):
        return LOGIN_UNKNOWN
    finally:
        try:
            session.send("DISCARD")
        except (_ReplyError, OSError, RedisError):
            pass  # The connection is closed next, which discards it as well.
    if LOGIN_CAN_WRITE in answers:
        return LOGIN_CAN_WRITE
    return LOGIN_READ_ONLY if answers == {LOGIN_READ_ONLY} else LOGIN_UNKNOWN


# One write of each kind. A login can be denied DEL and still allowed SET, so one refusal
# says little; a login refused all of these is one limited to reading and to commands not
# offered here. Nothing that empties a database is offered (FLUSHALL), held or not.
_KEY = object()
_WRITE_CHECKS: Tuple[Tuple[Any, ...], ...] = (
    ("DEL", _KEY), ("SET", _KEY, "x"), ("HSET", _KEY, "f", "x"), ("LPUSH", _KEY, "x"), ("SADD", _KEY, "x"),
    ("ZADD", _KEY, "1", "x"), ("EXPIRE", _KEY, "60"), ("INCR", _KEY), ("XADD", _KEY, "*", "f", "x"),
    ("EVAL", "return 1", "0"),
)


def _offer(session: _Session, *command: str) -> str:
    """What the server says to one write offered inside MULTI: whether this login may send it."""
    try:
        if session.send(*command) != "QUEUED":
            raise RedisError("protocol", "The server ran a command it was asked to hold")
        return LOGIN_CAN_WRITE
    except _ReplyError as exc:
        if exc.code == "NOPERM":
            # Refused for the key, not for the command: this login may write to other keys.
            return LOGIN_UNKNOWN if _about_one_key(exc) else LOGIN_READ_ONLY
        # Refused for another reason (a replica, a slot on another node) after the permission check passed.
        return LOGIN_CAN_WRITE if exc.code in ("READONLY", "MOVED", "ASK") else LOGIN_UNKNOWN


def probe(target: Target) -> Dict[str, Any]:
    """Sign in, and say what the server is and whether this login can write. Raises RedisError
    when Aurora could not use this login at all."""
    session = _open(target, deadline=time.monotonic() + PROBE_TIMEOUT_SECONDS)
    try:
        _run(session, "PING")
        facts = _facts(_parse_info(_run(session, "INFO")))
        facts["login_access"] = _write_access(session)
        return _printable(facts)
    finally:
        session.close()


def ping(target: Target, timeout: float) -> None:
    """Raises RedisError unless the instance answers within ``timeout`` seconds, all told."""
    session = _open(target, deadline=time.monotonic() + timeout)
    try:
        _run(session, "PING")
    finally:
        session.close()
