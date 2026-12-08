import socket
from unittest.mock import Mock
import pytest


def test_custom_mcp_targets_default_to_public(monkeypatch):
    from connectors.mcp_connector.net import allow_private_targets
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_TARGETS", raising=False)
    assert not allow_private_targets()


def test_dns_policy_checks_every_address_and_pins_the_connection(monkeypatch):
    from utils.web import outbound
    calls = []
    def resolve(host, port, **kwargs):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    opened = Mock()
    from urllib3.util import connection
    monkeypatch.setattr(connection, "create_connection", opened)
    conn = outbound.PublicHTTPSConnection("synthetic.example", port=443)
    conn._new_conn()
    assert opened.call_args.args[0] == ("8.8.8.8", 443)
    assert conn.host == "synthetic.example" and calls == ["synthetic.example"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p)) for ip in ("8.8.8.8", "10.0.0.5")])
    with pytest.raises(ValueError):
        outbound.checked_address("synthetic.example", 443)


def test_redirects_stay_within_the_authenticated_origin():
    from requests import Response
    from utils.web.outbound import ConnectorSession
    response = Response()
    response.status_code = 302
    response.url = "https://synthetic.example/a"
    response.headers["Location"] = "/b"
    with ConnectorSession() as session:
        assert session.get_redirect_target(response) == "/b"
        response.headers["Location"] = "https://other.example/b"
        with pytest.raises(ValueError):
            session.get_redirect_target(response)
