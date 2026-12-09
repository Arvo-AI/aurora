import socket
from unittest.mock import Mock
import pytest


def test_custom_mcp_targets_allow_private_addresses_unless_turned_off(monkeypatch):
    """Self-hosted installs keep their private MCP servers without a new setting."""
    from connectors.mcp_connector.net import allow_private_targets
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_TARGETS", raising=False)
    assert allow_private_targets()
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", "false")
    assert not allow_private_targets()


@pytest.mark.parametrize("address", ["10.1.2.3", "172.20.0.5", "192.168.1.9", "100.64.3.4", "fd00::5"])
def test_mcp_private_targets_follow_the_setting(monkeypatch, address):
    from connectors.mcp_connector.net import assert_allowed_target
    from requests.exceptions import InvalidURL
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", (address, 443))])
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_TARGETS", raising=False)
    assert_allowed_target("https://mcp.internal.example/mcp")
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", "false")
    with pytest.raises(InvalidURL):
        assert_allowed_target("https://mcp.internal.example/mcp")


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "::1", "fe80::1", "0.0.0.0",
                                     "fd00:ec2::254", "2002:a9fe:a9fe::1"])
def test_mcp_never_reaches_loopback_or_link_local(monkeypatch, address):
    from connectors.mcp_connector.net import assert_allowed_target
    from requests.exceptions import InvalidURL
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", (address, 443))])
    for value in ("true", "false"):
        monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", value)
        with pytest.raises(InvalidURL):
            assert_allowed_target("https://mcp.internal.example/mcp")


def test_the_shared_range_opens_only_with_the_private_ranges(monkeypatch):
    """A connector on an overlay network (100.64.0.0/10) works once private targets are allowed."""
    from utils.web import outbound
    monkeypatch.delenv("CONNECTOR_PRIVATE_HOSTS", raising=False)
    _resolve_to(monkeypatch, "100.64.3.4")
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "false")
    with pytest.raises(ValueError):
        _connect(monkeypatch, outbound.PublicHTTPSConnection)
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    assert _connect(monkeypatch, outbound.PublicHTTPSConnection) == ("100.64.3.4", 443)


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


def test_a_connector_follows_its_own_host_from_http_to_https():
    from requests import Response
    from utils.web.outbound import ConnectorSession
    response = Response()
    response.status_code = 301
    response.url = "http://synthetic.example/a"
    response.headers["Location"] = "https://synthetic.example/a"
    with ConnectorSession() as session:
        assert session.get_redirect_target(response) == "https://synthetic.example/a"
        response.headers["Location"] = "https://other.example/a"
        with pytest.raises(ValueError):
            session.get_redirect_target(response)
        response.url = "https://synthetic.example/a"
        response.headers["Location"] = "http://synthetic.example/a"
        with pytest.raises(ValueError):
            session.get_redirect_target(response)


def test_fetched_content_follows_redirects_and_each_hop_is_checked(monkeypatch):
    from requests import Response
    from utils.web import outbound
    response = Response()
    response.status_code = 302
    response.url = "http://short.example/r"
    response.headers["Location"] = "https://docs.example/runbook"
    mode = outbound._public_only.set(True)
    try:
        with outbound.ConnectorSession() as session:
            assert session.get_redirect_target(response) == "https://docs.example/runbook"
        monkeypatch.delenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", raising=False)
        _resolve_to(monkeypatch, "10.0.0.5")
        with pytest.raises(ValueError):
            _connect(monkeypatch, outbound.PublicHTTPSConnection, host="docs.example")
    finally:
        outbound._public_only.reset(mode)


def test_the_container_environment_is_read_as_before(monkeypatch, tmp_path):
    """An operator's proxy and CA bundle keep working; a caller cannot pick a proxy."""
    from requests.exceptions import InvalidURL
    from utils.web.outbound import ConnectorSession
    bundle = tmp_path / "ca.pem"
    bundle.write_text("fixture")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "direct.example")
    with ConnectorSession() as session:
        assert session.trust_env
        settings = session.merge_environment_settings("https://synthetic.example/a", {}, None, None, None)
        assert settings["verify"] == str(bundle)
        assert settings["proxies"].get("https") == "http://proxy.example:3128"
        direct = session.merge_environment_settings("https://direct.example/a", {}, None, None, None)
        assert not direct["proxies"].get("https")
        with pytest.raises(InvalidURL):
            session.request("GET", "https://synthetic.example/a", proxies={"https": "http://chosen.example:8080"})
    from utils.web.outbound import environment_proxy
    assert environment_proxy("https://synthetic.example/a") == "http://proxy.example:3128"
    assert not environment_proxy("https://direct.example/a")


def test_an_address_with_a_user_name_is_accepted():
    from utils.web.outbound import origin
    assert origin("https://user:secret@synthetic.example/a") == ("https", "synthetic.example", 443)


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


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "::1", "fe80::1", "0.0.0.0",
                                "fd00:ec2::254", "2002:a9fe:a9fe::1"])
def test_with_the_setting_on_a_connector_still_cannot_reach_loopback_or_link_local(monkeypatch, ip):
    """Allowing private targets opens private networks, not this host or the instance metadata address."""
    from utils.web import outbound
    _resolve_to(monkeypatch, ip)
    for hosts in ("", "internal.example"):
        monkeypatch.setenv("CONNECTOR_PRIVATE_HOSTS", hosts)
        for value in ("false", "true"):
            monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", value)
            with pytest.raises(ValueError):
                _connect(monkeypatch, outbound.PublicHTTPSConnection)


def test_fetched_content_reaches_private_addresses_only_with_the_one_setting(monkeypatch):
    """A runbook on an internal wiki works where the operator allowed private targets, and nowhere else."""
    from utils.web import outbound
    _resolve_to(monkeypatch, "10.0.0.5")
    mode = outbound._public_only.set(True)
    try:
        monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "false")
        monkeypatch.setenv("CONNECTOR_PRIVATE_HOSTS", "internal.example")
        with pytest.raises(ValueError):
            _connect(monkeypatch, outbound.PublicHTTPSConnection)
        monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
        assert _connect(monkeypatch, outbound.PublicHTTPSConnection) == ("10.0.0.5", 443)
    finally:
        outbound._public_only.reset(mode)


def test_the_setting_does_not_change_mcp_targets(monkeypatch):
    from connectors.mcp_connector.net import allow_private_targets
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_TARGETS", "false")
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    assert not allow_private_targets()
    monkeypatch.delenv("MCP_ALLOW_PRIVATE_TARGETS")
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "false")
    assert allow_private_targets()


def test_every_deployment_file_allows_private_connector_targets_and_an_unset_value_does_not(monkeypatch):
    """Self-hosted installs keep their internal connectors. A deployment that sets nothing refuses them."""
    from pathlib import Path
    import yaml
    from utils.web import outbound
    root = Path(__file__).resolve().parents[3]
    for name in ("docker-compose.yaml", "docker-compose.prod-local.yml", "docker-compose.airtight.yml"):
        assert "CONNECTOR_ALLOW_PRIVATE_TARGETS: ${CONNECTOR_ALLOW_PRIVATE_TARGETS:-true}" in (root / name).read_text(), name
    assert "\nCONNECTOR_ALLOW_PRIVATE_TARGETS=true\n" in (root / ".env.example").read_text()
    assert yaml.safe_load((root / "deploy/helm/aurora/values.yaml").read_text())["config"]["CONNECTOR_ALLOW_PRIVATE_TARGETS"] == "true"
    monkeypatch.delenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", raising=False)
    assert not outbound.allow_private_targets()
