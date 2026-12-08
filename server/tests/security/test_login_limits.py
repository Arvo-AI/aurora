import hashlib
import importlib
from pathlib import Path

from flask import Flask


def test_login_keys_use_the_transport_peer_and_normalized_account(monkeypatch):
    limits = importlib.import_module("utils.web.limiter_ext")
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    app = Flask(__name__)
    with app.test_request_context("/api/auth/login", json={"email": " MEMBER@example.test "},
                                  environ_base={"REMOTE_ADDR": "192.0.2.24"}):
        assert limits.get_login_ip_key() == "ip:192.0.2.24"
        assert limits.get_public_auth_rate_limit_key() == "email:" + hashlib.sha256(b"member@example.test").hexdigest()
    with app.test_request_context("/api/auth/login", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        assert not limits.is_rate_limit_exempt()


def test_trusted_ingress_uses_the_nearest_untrusted_peer(monkeypatch):
    limits = importlib.import_module("utils.web.limiter_ext")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "192.0.2.0/24")
    app = Flask(__name__)
    with app.test_request_context("/api/auth/login", headers={"X-Forwarded-For": "198.51.100.5, 192.0.2.6"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert limits.get_login_ip_key() == "ip:198.51.100.5"


def test_login_has_independent_limits_including_browser_entry():
    root = Path(__file__).resolve().parents[3]
    auth = (root / "server/routes/auth_routes.py").read_text()
    route = auth.split("@auth_bp.route('/login'", 1)[1].split("def login(", 1)[0]
    assert "key_func=get_login_ip_key" in route
    assert "key_func=get_public_auth_rate_limit_key" in route
    assert "deduct_when" in route
    chart = (root / "deploy/helm/aurora/templates/login-ingress.yaml").read_text()
    assert "/api/auth/callback/credentials" in chart and "limit-rpm" in chart
