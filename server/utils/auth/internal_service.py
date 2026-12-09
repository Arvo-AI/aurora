"""Authenticate service requests without exposing the credential to Flask handlers."""
import hmac
import logging

from flask import g, jsonify, request

logger = logging.getLogger(__name__)


def check_internal_service_secret(expected: str, *, exempt: bool):
    # Public webhooks can persist request metadata, so scrub exempt requests too.
    supplied = request.environ.pop("HTTP_X_INTERNAL_SECRET", "")
    g.had_internal_secret_header = bool(supplied)
    if exempt or not expected:
        return None
    if supplied and hmac.compare_digest(supplied.encode(), expected.encode()):
        return None
    logger.warning(
        "Rejected request missing/invalid X-Internal-Secret: %s %s from %s",
        request.method, request.path, request.remote_addr,
    )
    return jsonify({"error": "Forbidden: invalid or missing X-Internal-Secret header"}), 403
