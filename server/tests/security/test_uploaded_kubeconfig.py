"""Use declarative fixtures only. Never execute kubectl or contact a cluster."""
import asyncio
import json
import socket
from unittest.mock import Mock

import pytest

from routes.kubeconfig.kubeconfig_routes import _validate_kubeconfig


def sample():
    return {"apiVersion": "v1", "kind": "Config",
            "clusters": [{"name": "sample", "cluster": {"server": "https://cluster.example"}}],
            "contexts": [{"name": "sample", "context": {"cluster": "sample", "user": "reader"}}],
            "users": [{"name": "reader", "user": {"token": "fixture"}}],
            "current-context": "sample"}


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kw:
                        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])


@pytest.mark.parametrize(("section", "key"), [
    ("user", "exec"), ("user", "tokenFile"), ("user", "client-certificate"),
    ("user", "client-key"), ("user", "auth-provider"),
    ("cluster", "certificate-authority"), ("cluster", "proxy-url"),
])
def test_upload_accepts_only_inline_configuration(section, key):
    config = sample()
    config[section + "s"][0][section][key] = {}
    assert _validate_kubeconfig(json.dumps(config))[1]


def eks_style():
    config = sample()
    config["users"][0]["user"] = {"exec": {
        "apiVersion": "client.authentication.k8s.io/v1beta1", "command": "/usr/local/bin/aws",
        "args": ["eks", "get-token", "--cluster-name", "sample"]}}
    return config


def test_helper_kubeconfig_is_refused_with_the_program_and_the_way_out():
    error = _validate_kubeconfig(json.dumps(eks_style()))[1]
    assert "`aws`" in error
    assert "cluster agent" in error


def test_saved_helper_kubeconfig_reports_why_and_starts_no_terminal(monkeypatch):
    from utils.internal import api_handler
    from utils.kubectl import terminal_fallback
    run = Mock()
    monkeypatch.setattr(terminal_fallback, "run_in_terminal", run)
    result = asyncio.run(api_handler._execute_kubectl_with_kubeconfig(
        "fixture-user", "get pods", json.dumps(eks_style()), "sample", 30))
    assert result["success"] is False
    assert "helper program" in result["error"]
    run.assert_not_called()


def test_mixed_resolution_is_refused(monkeypatch):
    def answers(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 443))
                for addr in ("93.184.216.34", "127.0.0.1")]
    monkeypatch.setattr(socket, "getaddrinfo", answers)
    assert _validate_kubeconfig(json.dumps(sample()))[1]


def test_stored_configs_are_checked_and_only_selected_context_enters_terminal(monkeypatch):
    from utils.internal import api_handler
    from utils.kubectl import terminal_fallback
    run = Mock(return_value={"success": True})
    monkeypatch.setattr(terminal_fallback, "run_in_terminal", run)
    config = sample()
    config["users"].append({"name": "unused", "user": {"token": "another-fixture"}})
    result = asyncio.run(api_handler._execute_kubectl_with_kubeconfig(
        "fixture-user", "get pods", json.dumps(config), "sample", 30))
    assert result["success"]
    uid, argv, config, timeout = run.call_args.args
    assert uid == "fixture-user" and argv == ["get", "pods"] and timeout == 30
    assert len(config["users"]) == 1
    assert config["clusters"][0]["cluster"]["server"] == "https://93.184.216.34:443"
    assert config["clusters"][0]["cluster"]["tls-server-name"] == "cluster.example"



@pytest.mark.parametrize("times_out", [True, False])
def test_terminal_disposal_and_private_input(monkeypatch, times_out):
    from utils.kubectl import terminal_fallback as runner
    from utils.kubectl.uploaded_config import parse_config
    manager = Mock()
    manager.namespace = "untrusted"
    manager.core_v1.create_namespaced_pod.return_value.metadata.uid = "fixture-uid"
    monkeypatch.setattr(runner, "TerminalPodManager", lambda: manager)
    channel = Mock()
    channel.is_open.return_value = times_out
    channel.returncode = 0
    remote = Mock(return_value=channel)
    monkeypatch.setattr(runner, "stream", remote)
    cfg = parse_config(json.dumps(sample()), "sample")
    result = runner.run_in_terminal("sample-user", ["get", "pods"], cfg, 20)
    assert result["success"] is (not times_out)
    assert remote.call_args.args[2] == "untrusted"
    assert remote.call_args.kwargs["container"] == "terminal"
    assert "fixture" not in repr(remote.call_args.kwargs["command"])
    assert json.loads(channel.write_stdin.call_args.args[0]) == cfg
    channel.close.assert_called_once()
    manager.core_v1.delete_namespaced_pod.assert_called_once()
