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
# It opens together with the private ranges for custom MCP servers.
_SHARED = (ipaddress.ip_network("100.64.0.0/10"),)
_TRANSITION = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "fec0::/10")))
# Refused even where private targets are allowed: the IPv6 instance metadata address, which sits
# inside the private range, and 6to4, which can carry a link-local IPv4 address.
_NEVER_PRIVATE = tuple(map(ipaddress.ip_network, ("fd00:ec2::254/128", "2002::/16")))


def origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise requests.exceptions.InvalidURL("An HTTP(S) endpoint is required")
    host = parsed.hostname.rstrip(".").lower()
    if not host or "%" in host or any(c.isspace() for c in host):
        raise requests.exceptions.InvalidURL("Invalid endpoint host")
    return parsed.scheme, host, parsed.port or (443 if parsed.scheme == "https" else 80)


def checked_address(host, port, **policy):
    """Resolve once and return the address to connect to. See checked_addresses."""
    return checked_addresses(host, port, **policy)[0]


def checked_addresses(host, port, *, private=False, shared=False, any_address=False, internal=False):
    """Resolve once and return every address, in the resolver's order, once each.

    any_address is a connector where the operator allowed private targets, and internal is a
    custom MCP server where private targets are allowed. Both reach the private and shared
    ranges. Loopback, link-local (the instance metadata address included), reserved,
    multicast and unspecified addresses are refused in every mode.
    """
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
        if internal or any_address:
            if (address.is_loopback or address.is_link_local or address.is_reserved
                    or address.is_multicast or address.is_unspecified
                    or any(address in network for network in _NEVER_PRIVATE)):
                raise requests.exceptions.InvalidURL("Endpoint resolves to a non-public address")
            continue
        public = (address.is_global and not address.is_multicast and not address.is_reserved
                  and not any(address in network for network in _TRANSITION))
        allowed = (_PRIVATE if private else ()) + (_SHARED if shared else ())
        if not public and not any(address in network for network in allowed):
            raise requests.exceptions.InvalidURL("Endpoint resolves to a non-public address")
    return list(dict.fromkeys(str(address) for address in addresses))


def allow_private_targets():
    """True when the operator has allowed every connector to use a private network address."""
    return os.getenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "false").strip().lower() == "true"


def allowed_private_host(host):
    if allow_private_targets():
        return True
    configured = os.getenv("CONNECTOR_PRIVATE_HOSTS", "")
    return host.lower().rstrip(".") in {s.strip().lower().rstrip(".") for s in configured.split(",") if s.strip()}


def environment_proxy(url):
    """The proxy the operator configured on the container for this address, if any."""
    return requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))


class _CheckedConnection:
    def _new_conn(self):
        # Fetched content (runbooks, pages) follows the one deployment-wide setting, not the host list.
        allowed = allow_private_targets() if _public_only.get() else allowed_private_host(self.host)
        address = checked_address(self.host, self.port, any_address=allowed)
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
    """Checks the address of every direct connection.

    The operator's environment is read as before: a proxy and a CA bundle configured on the
    container keep working. Only a proxy handed in by the caller is refused.
    """

    def __init__(self):
        super().__init__()
        self.mount("https://", _Adapter())
        self.mount("http://", _Adapter())

    def request(self, method, url, **kwargs):
        if kwargs.get("proxies"):
            raise requests.exceptions.InvalidURL("A connector cannot choose its own proxy")
        return super().request(method, url, **kwargs)

    def send(self, request, **kwargs):
        origin(request.url)
        return super().send(request, **kwargs)

    def get_redirect_target(self, response):
        redirect = super().get_redirect_target(response)
        if not redirect:
            return redirect
        target, source = origin(urljoin(response.url, redirect)), origin(response.url)
        # Fetched content carries no connector credential; each hop's address is still checked.
        if _public_only.get() or target == source:
            return redirect
        if source[0] == "http" and target[0] == "https" and target[1] == source[1]:
            return redirect
        raise requests.exceptions.InvalidURL("Connector redirected outside its configured origin")


def connector_request(method, url, **kwargs):
    with ConnectorSession() as session:
        return session.request(method, url, **kwargs)


def public_request(method, url, **kwargs):
    """Fetch content named by a link. A private address needs the deployment-wide setting."""
    mode = _public_only.set(True)
    try:
        return connector_request(method, url, **kwargs)
    finally:
        _public_only.reset(mode)
