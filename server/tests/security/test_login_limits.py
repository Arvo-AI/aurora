import hashlib
import importlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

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


def test_general_limits_read_forwarded_headers_when_no_proxy_is_named(monkeypatch):
    """Users behind one ingress keep separate allowances, as in earlier releases; sign-in stays on the peer."""
    limits = importlib.import_module("utils.web.limiter_ext")
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    app = Flask(__name__)
    with app.test_request_context("/api/incidents", headers={"X-Forwarded-For": "198.51.100.5, 192.0.2.6"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert limits._get_remote_ip() == "198.51.100.5"
        assert limits.get_login_address() == "192.0.2.7"
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "203.0.113.0/24")
    with app.test_request_context("/api/incidents", headers={"X-Forwarded-For": "198.51.100.5"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert limits._get_remote_ip() == "192.0.2.7"


def test_trusted_ingress_uses_the_nearest_untrusted_peer(monkeypatch):
    limits = importlib.import_module("utils.web.limiter_ext")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "192.0.2.0/24")
    app = Flask(__name__)
    with app.test_request_context("/api/auth/login", headers={"X-Forwarded-For": "198.51.100.5, 192.0.2.6"},
                                  environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert limits.get_login_ip_key() == "ip:198.51.100.5"


def test_an_address_counts_as_vouched_only_when_a_named_proxy_forwarded_it(monkeypatch):
    limits = importlib.import_module("utils.web.limiter_ext")
    app = Flask(__name__)
    forwarded = {"headers": {"X-Forwarded-For": "198.51.100.5"}, "environ_base": {"REMOTE_ADDR": "192.0.2.7"}}
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    with app.test_request_context("/api/auth/login", **forwarded):
        assert (limits.get_login_address(), limits.login_address_vouched()) == ("192.0.2.7", False)
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "192.0.2.0/24")
    with app.test_request_context("/api/auth/login", **forwarded):
        assert (limits.get_login_address(), limits.login_address_vouched()) == ("198.51.100.5", True)
    # The frontend connected but passed no browser address on: still the frontend's own address.
    with app.test_request_context("/api/auth/login", environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert (limits.get_login_address(), limits.login_address_vouched()) == ("192.0.2.7", False)
    # A peer outside the named networks is not believed.
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "203.0.113.0/24")
    with app.test_request_context("/api/auth/login", **forwarded):
        assert (limits.get_login_address(), limits.login_address_vouched()) == ("192.0.2.7", False)


class FakeRedis:
    """The few commands the counter uses, safe to call from several threads."""

    def __init__(self):
        self.values, self.expiry, self.lock = {}, {}, threading.Lock()

    def incr(self, key):
        with self.lock:
            self.values[key] = int(self.values.get(key, 0)) + 1
            return self.values[key]

    def decr(self, key):
        with self.lock:
            self.values[key] = int(self.values.get(key, 0)) - 1
            return self.values[key]

    def expire(self, key, seconds):
        self.expiry[key] = seconds

    def ttl(self, key):
        return self.expiry.get(key, -1)

    def exists(self, key):
        return int(key in self.values)

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.expiry[key] = ex


def test_the_vouching_check_sees_the_real_peer_behind_the_proxy_header_middleware(monkeypatch):
    """main_compute wraps the app in ProxyFix, which swaps remote_addr for the forwarded address before any view runs."""
    from werkzeug.middleware.proxy_fix import ProxyFix
    from utils.web import limiter_ext
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_CIDRS", "10.0.0.0/24")
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)   # as in main_compute
    results = []

    def view():
        # Kept out of the response body: the view only records what the check saw.
        results.append(limiter_ext._vouched())
        return "", 204

    app.add_url_rule("/", view_func=view)
    client = app.test_client()

    def seen(peer, forwarded=None):
        headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        client.get("/", environ_base={"REMOTE_ADDR": peer}, headers=headers)
        return tuple(results.pop())
    # The frontend, inside the named network, forwards a browser address: counted per address.
    assert seen("10.0.0.5", "203.0.113.7") == ("203.0.113.7", True)
    # A caller outside it sends the same header: the header is ignored and its own address is used.
    assert seen("198.51.100.9", "203.0.113.7") == ("198.51.100.9", False)
    assert seen("10.0.0.5") == ("10.0.0.5", False)


@pytest.fixture
def attempts(monkeypatch):
    module = importlib.import_module("utils.auth.login_attempts")
    store = FakeRedis()
    monkeypatch.setattr(module, "get_redis_client", lambda: store)
    monkeypatch.setenv("RATE_LIMITING_ENABLED", "true")
    return module


def wrong_password(attempts, email, address):
    attempt = attempts.begin(email, address)
    if not attempt.refused:
        attempt.failed()
    attempt.close()
    return not attempt.refused


def test_parallel_wrong_passwords_cannot_exceed_the_allowance(attempts):
    with ThreadPoolExecutor(max_workers=25) as pool:
        allowed = list(pool.map(lambda _: wrong_password(attempts, "owner@example.test", "198.51.100.9"), range(60)))
    assert sum(allowed) == 5


def test_guessing_from_one_address_does_not_lock_out_the_owner(attempts):
    for _ in range(40):
        wrong_password(attempts, "owner@example.test", "198.51.100.9")
    assert attempts.begin("owner@example.test", "198.51.100.9").refused
    owner = attempts.begin("owner@example.test", "203.0.113.4")
    assert not owner.refused
    assert owner.retry_after == 0


def test_successful_sign_ins_are_not_counted(attempts):
    for _ in range(30):
        attempt = attempts.begin("owner@example.test", "203.0.113.4")
        assert not attempt.refused
        attempt.succeeded()
        attempt.close()


def test_spread_out_guessing_is_capped_but_a_known_address_still_gets_in(attempts):
    owner = attempts.begin("owner@example.test", "203.0.113.4")
    owner.succeeded()
    for n in range(attempts.ACCOUNT_LIMIT):
        assert wrong_password(attempts, "owner@example.test", f"198.51.100.{n}")
    assert attempts.begin("owner@example.test", "192.0.2.77").refused
    assert not attempts.begin("owner@example.test", "203.0.113.4").refused


def test_a_try_that_errors_is_handed_back(attempts):
    for _ in range(30):
        attempt = attempts.begin("owner@example.test", "203.0.113.4")
        assert not attempt.refused
        attempt.close()


FRONTEND = "10.0.0.8"   # every browser sign-in arrives from here when no proxy vouches for an address


def unvouched_wrong_password(attempts, email):
    attempt = attempts.begin(email, FRONTEND, vouched=False)
    if not attempt.refused:
        attempt.failed()
    attempt.close()
    return not attempt.refused


def test_without_a_vouched_address_a_few_wrong_passwords_do_not_lock_the_owner_out(attempts):
    for _ in range(40):
        assert unvouched_wrong_password(attempts, "owner@example.test")
    owner = attempts.begin("owner@example.test", FRONTEND, vouched=False)
    assert not owner.refused
    owner.succeeded()


def test_without_a_vouched_address_guessing_stops_at_the_account_limit_for_everyone(attempts):
    owner = attempts.begin("owner@example.test", FRONTEND, vouched=False)
    owner.succeeded()   # signing in from the shared address earns no exemption
    with ThreadPoolExecutor(max_workers=25) as pool:
        allowed = list(pool.map(lambda _: unvouched_wrong_password(attempts, "owner@example.test"),
                                range(attempts.ACCOUNT_LIMIT + 40)))
    assert sum(allowed) == attempts.ACCOUNT_LIMIT
    refused = attempts.begin("owner@example.test", FRONTEND, vouched=False)
    assert refused.refused and refused.retry_after >= 1
    assert not attempts.begin("other@example.test", FRONTEND, vouched=False).refused
