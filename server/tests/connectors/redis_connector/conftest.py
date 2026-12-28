"""A small Redis look-alike on a real socket, and the patches the route and tool tests share."""

import contextlib
import socket
import threading
from unittest.mock import MagicMock

import pytest

import utils.cache.redis_client as redis_client


@pytest.fixture(autouse=True)
def _no_live_redis(monkeypatch):
    """Keep these tests off Aurora's own Redis: importing the tools builds a client for it."""
    monkeypatch.setattr(redis_client, "get_redis_client", MagicMock)
    from connectors.redis_connector import client

    monkeypatch.setattr(client, "_own_ids", lambda: {"the-run-id-of-auroras-own-redis"})
    # redis_overview waits a second to see which totals are rising.
    monkeypatch.setattr(client, "_SAMPLE_SECONDS", 0)


def encode(reply) -> bytes:
    """A Python value as a RESP2 reply. An Exception is an error reply, bytes go out as written."""
    if isinstance(reply, Exception):
        return f"-{reply}\r\n".encode()
    if isinstance(reply, bytes):
        return reply
    if reply in ("OK", "QUEUED", "PONG"):
        return f"+{reply}\r\n".encode()
    if isinstance(reply, int):
        return f":{reply}\r\n".encode()
    if reply is None:
        return b"$-1\r\n"
    if isinstance(reply, str):
        data = reply.encode()
        return b"$%d\r\n%s\r\n" % (len(data), data)
    return b"*%d\r\n" % len(reply) + b"".join(encode(item) for item in reply)


class FakeRedis:
    """Answers each command with ``handler(args)`` and remembers every command it was sent."""

    def __init__(self, handler):
        self.handler = handler
        self.commands = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn):
        reader = conn.makefile("rb")
        with contextlib.suppress(OSError, ValueError), conn:
            while True:
                header = reader.readline()
                if not header.startswith(b"*"):
                    return
                args = []
                for _ in range(int(header[1:])):
                    size = int(reader.readline()[1:])
                    args.append(reader.read(size + 2)[:-2].decode("utf-8", "surrogateescape"))
                self.commands.append(args)
                conn.sendall(encode(self.handler(args)))

    def sent(self):
        """The command names, upper case, in the order they arrived."""
        return [args[0].upper() for args in self.commands]

    def close(self):
        self._server.close()


@pytest.fixture
def fake_redis(monkeypatch):
    """Start a FakeRedis with a handler; the address check is told loopback is fine."""
    from connectors.redis_connector import client

    servers = []
    monkeypatch.setattr(client, "checked_addresses", lambda host, port, **policy: ["127.0.0.1"])

    def start(handler):
        server = FakeRedis(handler)
        servers.append(server)
        return server, client.Target(host="redis.example.com", port=server.port, tls=False, username="aurora", password="pw")

    yield start
    for server in servers:
        server.close()
