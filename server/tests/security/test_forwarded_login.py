import importlib.metadata
from pathlib import Path
import shutil
import subprocess

from flask import Flask
import pytest

ROOT = Path(__file__).resolve().parents[3]


def test_hosted_client_address_is_one_ingress_supplied_value():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the frontend request check")
    script = """
        import { loginForwardingHeaders as forward } from './client/src/lib/login-address.mjs';
        import assert from 'node:assert/strict';
        const h = new Headers({'x-real-ip':'192.0.2.11','x-forwarded-for':'192.0.2.80'});
        assert.deepEqual(forward(h, true), {'X-Forwarded-For':'192.0.2.11'});
        assert.deepEqual(forward(h, false), {});
        h.delete('x-real-ip');
        assert.deepEqual(forward(h, true), {});
    """
    subprocess.run([node, "--input-type=module", "-e", script],
                   cwd=ROOT, check=True, capture_output=True)
    assert "loginForwardingHeaders(request.headers" in (ROOT / "client/src/auth.ts").read_text()


def test_chart_requires_trusted_peers_for_ingress_with_limiting():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("Helm is needed for chart assertions")
    proc = subprocess.run([helm, "template", "fixture", str(ROOT / "deploy/helm/aurora"),
        "--set", "ingress.enabled=true", "--set-string", "config.RATE_LIMITING_ENABLED=true",
        "--set-string", "secrets.websocket.existingSecret=fixture", "--set-string", "secrets.app.existingSecret=fixture-app"],
        capture_output=True, text=True)
    assert proc.returncode and "AUTH_TRUSTED_PROXY_CIDRS" in proc.stderr


def test_enabled_limiter_keeps_clients_separate_behind_one_peer(monkeypatch):
    try: importlib.metadata.version("Flask-Limiter")
    except importlib.metadata.PackageNotFoundError: pytest.skip("Requires real Flask-Limiter")
    from flask_limiter import Limiter
    from utils.web.limiter_ext import get_login_ip_key
    app = Flask(__name__)
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS","192.0.2.7/32")
    limiter = Limiter(key_func=get_login_ip_key, app=app, storage_uri="memory://", enabled=True)
    @app.post("/api/auth/login")
    @limiter.limit("1 per minute")
    def login():
        return "", 204
    client = app.test_client()
    def request_from(peer, forwarded):
        return client.post("/api/auth/login", environ_base={"REMOTE_ADDR":peer}, headers={"X-Forwarded-For":forwarded}).status_code
    assert request_from("192.0.2.7","198.51.100.1") == 204
    assert request_from("192.0.2.7","198.51.100.2") == 204
    assert request_from("192.0.2.7","198.51.100.77, 198.51.100.1") == 429
    assert request_from("198.51.100.3","192.0.2.80") == 204
    assert request_from("198.51.100.3","192.0.2.81") == 429
