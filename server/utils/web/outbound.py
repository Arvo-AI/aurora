"""Destination policy for HTTP connections to user-configured servers."""
import ipaddress
from contextvars import ContextVar
import os
import socket
from urllib.parse import urljoin, urlsplit

import requests
from urllib3 import connectionpool
from urllib3.connection import HTTPConnection, HTTPSConnection

_public_only = ContextVar("connector_public_only", default=False)
_PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
# Carrier-grade NAT space: overlay networks and some managed cluster networks hand it out.
# Only custom MCP servers reach it, and only while private MCP targets are allowed.
_SHARED = (ipaddress.ip_network("100.64.0.0/10"),)
_TRANSITION = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "fec0::/10")))


def origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise requests.exceptions.InvalidURL("An HTTP(S) endpoint without embedded credentials is required")
    host = parsed.hostname.rstrip(".").lower()
    if not host or "%" in host or any(c.isspace() for c in host):
        raise requests.exceptions.InvalidURL("Invalid endpoint host")
    return parsed.scheme, host, parsed.port or (443 if parsed.scheme == "https" else 80)


def checked_address(host, port, *, private=False, shared=False):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    except (OSError, ValueError) as exc:
        raise requests.exceptions.InvalidURL("Could not resolve the endpoint") from exc
    if not addresses:
        raise requests.exceptions.InvalidURL("Endpoint has no address")
    for address in addresses:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        public = (address.is_global and not address.is_multicast and not address.is_reserved
                  and not any(address in network for network in _TRANSITION))
        allowed = (_PRIVATE if private else ()) + (_SHARED if shared else ())
        if not public and not any(address in network for network in allowed):
            raise requests.exceptions.InvalidURL("Endpoint resolves to a non-public address")
    return str(addresses[0])


def allow_private_targets():
    """True when the operator has allowed every connector to use a private network address."""
    return os.getenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "false").strip().lower() == "true"


def allowed_private_host(host):
    if allow_private_targets():
        return True
    configured = os.getenv("CONNECTOR_PRIVATE_HOSTS", "")
    return host.lower().rstrip(".") in {s.strip().lower().rstrip(".") for s in configured.split(",") if s.strip()}


class _CheckedConnection:
    def _new_conn(self):
        address = checked_address(self.host, self.port, private=not _public_only.get() and allowed_private_host(self.host))
        # urllib3 retains its error mapping and uses the original name for TLS once the socket is open.
        host = self._dns_host
        try:
            self._dns_host = address
            return super()._new_conn()
        finally:
            self._dns_host = host


class PublicHTTPConnection(_CheckedConnection, HTTPConnection):
    pass


class PublicHTTPSConnection(_CheckedConnection, HTTPSConnection):
    pass


class _HTTPPool(connectionpool.HTTPConnectionPool):
    ConnectionCls = PublicHTTPConnection


class _HTTPSPool(connectionpool.HTTPSConnectionPool):
    ConnectionCls = PublicHTTPSConnection


class _Adapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


class ConnectorSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False
        self.mount("https://", _Adapter())
        self.mount("http://", _Adapter())

    def send(self, request, **kwargs):
        origin(request.url)
        if kwargs.get("proxies"):
            raise requests.exceptions.InvalidURL("Connector proxies require an enforcing egress gateway")
        return super().send(request, **kwargs)

    def get_redirect_target(self, response):
        redirect = super().get_redirect_target(response)
        if redirect and origin(urljoin(response.url, redirect)) != origin(response.url):
            raise requests.exceptions.InvalidURL("Connector redirected outside its configured origin")
        return redirect


def connector_request(method, url, **kwargs):
    with ConnectorSession() as session:
        return session.request(method, url, **kwargs)


def public_request(method, url, **kwargs):
    """Public content must stay public even when a connector has an approved private host."""
    mode = _public_only.set(True)
    try:
        return connector_request(method, url, **kwargs)
    finally:
        _public_only.reset(mode)
