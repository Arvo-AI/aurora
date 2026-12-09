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


def _resolve_to(monkeypatch, ip):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))])


def _connect(monkeypatch, connection_class, host="internal.example"):
    opened = Mock()
    from urllib3.util import connection
    monkeypatch.setattr(connection, "create_connection", opened)
    connection_class(host, port=443)._new_conn()
    return opened.call_args.args[0]


def test_private_connector_addresses_are_refused_unless_allowed(monkeypatch):
    from utils.web import outbound
    monkeypatch.delenv("CONNECTOR_PRIVATE_HOSTS", raising=False)
    _resolve_to(monkeypatch, "10.0.0.5")
    for value in (None, "false", "", "1", "yes"):
        if value is None:
            monkeypatch.delenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", raising=False)
        else:
            monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", value)
        with pytest.raises(ValueError):
            _connect(monkeypatch, outbound.PublicHTTPSConnection)


@pytest.mark.parametrize("value", ["true", "TRUE", " true "])
def test_one_setting_allows_every_private_connector_address(monkeypatch, value):
    from utils.web import outbound
    monkeypatch.delenv("CONNECTOR_PRIVATE_HOSTS", raising=False)
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", value)
    for ip in ("10.0.0.5", "172.16.4.4", "192.168.0.27"):
        _resolve_to(monkeypatch, ip)
        assert _connect(monkeypatch, outbound.PublicHTTPSConnection) == (ip, 443)
        assert _connect(monkeypatch, outbound.PublicHTTPConnection) == (ip, 443)


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "0.0.0.0", "100.64.0.1"])
def test_the_setting_never_opens_loopback_or_link_local(monkeypatch, ip):
    from utils.web import outbound
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    _resolve_to(monkeypatch, ip)
    with pytest.raises(ValueError):
        _connect(monkeypatch, outbound.PublicHTTPSConnection)


def test_public_content_stays_public_with_the_setting_on(monkeypatch):
    from utils.web import outbound
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    _resolve_to(monkeypatch, "10.0.0.5")
    mode = outbound._public_only.set(True)
    try:
        with pytest.raises(ValueError):
            _connect(monkeypatch, outbound.PublicHTTPSConnection)
    finally:
        outbound._public_only.reset(mode)


def test_the_setting_does_not_change_mcp_targets(monkeypatch):
    from connectors.mcp_connector.net import allow_private_targets
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_TARGETS", raising=False)
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    assert not allow_private_targets()


def test_every_deployment_file_carries_the_setting_off_by_default():
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[3]
    for name in ("docker-compose.yaml", "docker-compose.prod-local.yml", "docker-compose.airtight.yml"):
        assert "CONNECTOR_ALLOW_PRIVATE_TARGETS: ${CONNECTOR_ALLOW_PRIVATE_TARGETS:-false}" in (root / name).read_text(), name
    assert "\nCONNECTOR_ALLOW_PRIVATE_TARGETS=false\n" in (root / ".env.example").read_text()
    assert yaml.safe_load((root / "deploy/helm/aurora/values.yaml").read_text())["config"]["CONNECTOR_ALLOW_PRIVATE_TARGETS"] == "false"
