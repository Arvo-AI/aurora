"""Shared Flask-Limiter utilities."""

import hashlib
from utils.auth.internal_key import matches_internal_secret
from functools import lru_cache
from ipaddress import ip_address, ip_network
import logging
import os
from typing import Optional

from flask import current_app, g, jsonify, request
from flask_limiter import Limiter

from config.rate_limiting import (
    DEFAULT_RATE_LIMITS,
    RATE_LIMIT_ERROR_RESPONSE,
    RATE_LIMIT_HEADERS_ENABLED,
    RATE_LIMIT_STORAGE_URL,
    RATE_LIMIT_STRATEGY,
    RATE_LIMITING_ENABLED,
)
from utils.auth.stateless_auth import get_user_id_from_request
from utils.cache.redis_client import get_redis_ssl_kwargs
from utils.log_sanitizer import sanitize


@lru_cache(maxsize=8)
def _trusted_networks(configured):
    networks = tuple(ip_network(value.strip()) for value in configured.split(",") if value.strip())
    if any(network.prefixlen == 0 for network in networks):
        raise ValueError("AUTH_TRUSTED_PROXY_CIDRS must be limited to trusted proxy networks")
    return networks


def _verified_frontend():
    # Flask-Limiter may resolve its key before the service authentication hook.
    verified = getattr(g, "internal_service_verified", None)
    if verified is not None:
        return verified
    supplied = request.headers.get("X-Internal-Secret", "")
    expected = os.environ.get("INTERNAL_API_SECRET", "")
    return matches_internal_secret(expected, supplied)


def _get_remote_ip() -> str:
    """The caller's address for the general request limits."""
    if os.getenv("AUTH_TRUSTED_PROXY_CIDRS", ""):
        return _vouched_address()
    # No proxy networks are named: read the forwarded headers as earlier releases do,
    # so users behind one ingress keep separate allowances.
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip
    return request.remote_addr or "unknown"


def _peer() -> str:
    """The address that opened the connection to this server.

    main_compute wraps the app in ProxyFix, which replaces request.remote_addr with the
    last X-Forwarded-For entry whoever sent it. The check below is about who is
    connected, so it reads the address ProxyFix set aside.
    """
    original = request.environ.get("werkzeug.proxy_fix.orig") or {}
    return original.get("REMOTE_ADDR") or request.remote_addr or "unknown"


def _vouched() -> tuple:
    """The caller's address, and whether a configured proxy network forwarded it."""
    peer = _peer()
    configured = os.getenv("AUTH_TRUSTED_PROXY_CIDRS", "")
    if not configured:
        return peer, False
    try:
        trusted = _trusted_networks(configured)
        address = ip_address(peer)
        hops = request.headers.get("X-Forwarded-For", "").split(",")
        if len(hops) > 16:
            return peer, False
        forwarded = False
        for hop in reversed(hops):
            if not hop.strip() or not any(address in network for network in trusted):
                break
            address = ip_address(hop.strip())
            forwarded = True
        return str(address), forwarded
    except ValueError:
        return peer, False


def _vouched_address() -> str:
    """Use forwarded addresses only behind operator-configured proxy networks."""
    return _vouched()[0]


def get_login_address() -> str:
    """The address a sign-in came from, as far as the configured proxies vouch for it."""
    return _vouched_address()


def login_address_vouched() -> bool:
    """False when the sign-in address is only the peer that connected, which is the frontend for every browser."""
    return _vouched()[1]


def get_login_ip_key() -> str:
    if _verified_frontend() and not request.headers.get("X-Forwarded-For"):
        # A direct development frontend has no authenticated browser address.
        return "frontend:" + get_public_auth_rate_limit_key()
    return f"ip:{_vouched_address()}"


def get_rate_limit_key() -> str:
    """Use the user id when available, otherwise fall back to the caller IP."""
    user_id = get_user_id_from_request()
    if user_id and user_id != "anonymous" and _verified_frontend():
        return f"user:{user_id}"
    return f"ip:{_get_remote_ip()}"


def get_public_auth_rate_limit_key() -> str:
    """Key unauthenticated auth routes by the submitted email, not the caller IP.

    Browser traffic reaches the backend only through the Next.js proxy, and these
    routes deliberately carry no X-User-ID, so get_rate_limit_key() would bucket
    every caller under the proxy's own address — one global allowance for the
    whole deployment, cheap to exhaust, and one person's resets would 429
    everyone else's.

    Hashed so reset traffic doesn't write email addresses into Redis keys.
    Rotating the address still escapes this bucket, which is why the
    security-critical limits are per-account and enforced in the DB (the
    reset-code cooldown and the attempt cap), not here.
    """
    email = ""
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        raw_email = data.get("email")
        if isinstance(raw_email, str):
            email = raw_email.strip().lower()

    # No usable address (malformed body, or absurdly long) — fall back to the IP
    # bucket rather than hashing junk into its own unlimited key.
    if not email or len(email) > 254:
        return f"ip:{_get_remote_ip()}"

    return f"email:{hashlib.sha256(email.encode('utf-8')).hexdigest()}"


def _is_local() -> bool:
    """Who is connected, not who a forwarded header says: anyone can send one.

    A proxy on this host also connects from here, but it names the caller it forwards.
    """
    forwarded = request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP")
    return _peer() in {"127.0.0.1", "::1"} and not forwarded


def is_rate_limit_exempt() -> bool:
    """Allow health checks, metrics, and trusted internal traffic to skip limits."""
    if request.endpoint == "auth.login" or request.path.rstrip("/") == "/api/auth/login":
        return False
    if _is_local():
        return True

    # Exempt Kubernetes health probe endpoints regardless of blueprint/function naming
    endpoint = request.endpoint or ""
    if endpoint in {"health", "healthz", "ready", "liveness", "readiness_check"}:
        return True

    # Handle fully-qualified blueprint endpoints like "health.readiness_check" or similar
    if any(keyword in endpoint for keyword in {"readiness", "liveness", "health", "ready"}):
        return True

    # Exempt incidents read endpoints (frequent polling for real-time updates)
    if request.path.startswith("/api/incidents") and request.method in ('GET', 'HEAD', 'OPTIONS'):
        return True
    
    # Exempt connected accounts endpoint (frequently polled by connector status hooks)
    if request.path.startswith("/api/connected-accounts") and request.method in ('GET', 'HEAD', 'OPTIONS'):
        return True

    if request.path.startswith("/metrics") or request.path.startswith("/status"):
        return True

    admin_token = (
        current_app.config.get("RATE_LIMIT_BYPASS_TOKEN")
        or os.getenv("RATE_LIMIT_BYPASS_TOKEN")
    )
    provided_token = request.headers.get("X-Rate-Limit-Bypass")
    return bool(admin_token and provided_token == admin_token)


def get_rate_limit_error_response(retry_after: Optional[int] = None) -> dict:
    """Return a JSON-friendly error payload used by the 429 handler."""
    response = RATE_LIMIT_ERROR_RESPONSE.copy()
    if retry_after:
        response["retry_after_seconds"] = retry_after
        response["message"] = f"Too many requests. Please try again in {retry_after} seconds."
    return response


def log_rate_limit_hit(user_id: Optional[str] = None, endpoint: Optional[str] = None) -> None:
    """Centralised logging helper so we stay consistent across services."""
    logger = logging.getLogger(__name__)
    logger.warning(
        "Rate limit hit: user=%s, ip=%s, endpoint=%s",
        sanitize(user_id or "anonymous"),
        sanitize(_get_remote_ip()),
        sanitize(endpoint or request.endpoint),
    )


limiter = Limiter(
    key_func=get_rate_limit_key,
    default_limits=DEFAULT_RATE_LIMITS,
    strategy=RATE_LIMIT_STRATEGY,
    storage_uri=RATE_LIMIT_STORAGE_URL,
    storage_options=get_redis_ssl_kwargs(),
    enabled=RATE_LIMITING_ENABLED,
    headers_enabled=RATE_LIMIT_HEADERS_ENABLED,
)


@limiter.request_filter
def _exempt_rate_limited_requests() -> bool:
    return is_rate_limit_exempt()


def register_rate_limit_handlers(app) -> None:
    """Attach a JSON 429 handler to the Flask app."""
    if RATE_LIMITING_ENABLED and not os.getenv("AUTH_TRUSTED_PROXY_CIDRS", "").strip():
        logging.getLogger(__name__).warning(
            "AUTH_TRUSTED_PROXY_CIDRS is empty, so the backend cannot tell where a sign-in came from: "
            "failed sign-ins are limited per account only. Set AUTH_TRUSTED_PROXY_CIDRS and "
            "AUTH_TRUST_INGRESS_CLIENT_IP=true to also limit them per address."
        )

    @app.errorhandler(429)
    def _ratelimit_handler(exc):  # type: ignore[unused-variable]
        retry_after = getattr(exc, "retry_after", None)
        log_rate_limit_hit(get_user_id_from_request(), request.endpoint)
        return jsonify(get_rate_limit_error_response(retry_after)), 429


__all__ = [
    "get_public_auth_rate_limit_key",
    "get_rate_limit_key",
    "get_rate_limit_error_response",
    "is_rate_limit_exempt",
    "limiter",
    "log_rate_limit_hit",
    "register_rate_limit_handlers",
]
