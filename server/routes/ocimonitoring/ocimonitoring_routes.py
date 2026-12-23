"""Oracle Cloud Monitoring alarms and Events as an alert source.

Oracle Notifications delivers a topic's messages to an HTTPS subscription. It
sends HTTP basic auth when the subscription URL carries a user name and
password, but only in answer to a challenge: its first attempt has no
Authorization header, and it repeats the request with one after a 401 that
says `WWW-Authenticate: Basic`. So a request without credentials is answered
with that challenge, and is not counted as a rejected one.

A new subscription is pending until its confirmation URL is opened. The first
delivery carries it; Aurora opens it from a task, after checking that it points
at Oracle's Notifications service (routes/ocimonitoring/tasks.py).
"""

import logging
from urllib.parse import quote, urlsplit

from flask import Blueprint, jsonify, request

from routes.ocimonitoring.tasks import PROVIDER, confirm_subscription, process_ocimonitoring_alert
from services.alert_sources import connection
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.web.webhook_secrets import basic_auth_matches

logger = logging.getLogger(__name__)

ocimonitoring_bp = Blueprint("ocimonitoring", __name__)

SOURCE = connection.WebhookSource(provider=PROVIDER, display_name="Oracle Cloud Monitoring")
# Basic auth needs a user name; it identifies nothing and is not checked.
WEBHOOK_USERNAME = "aurora"
_CHALLENGE = {"WWW-Authenticate": 'Basic realm="Aurora", charset="UTF-8"'}
_CONFIRMATION = "SubscriptionConfirmation"


def _challenge(message: str):
    """A 401 that asks for basic auth: Oracle sends the password only after one."""
    response = jsonify({"error": message})
    response.status_code = 401
    response.headers.update(_CHALLENGE)
    return response


def _base_url() -> str:
    return external_backend_url() or request.host_url.rstrip("/")


def _investigation(user_id, _creds):
    """The alarm only says what fired. Reading the tenancy is done with the
    Oracle Cloud connector, which is connected separately."""
    from utils.auth.stateless_auth import get_connected_providers

    return {"ready": "oci" in get_connected_providers(user_id)}


@ocimonitoring_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    body, code = connection.status(user_id, SOURCE, investigation=_investigation)
    return jsonify(body), code


@ocimonitoring_bp.route("/connect", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def connect(user_id):
    body, code = connection.connect(user_id, SOURCE)
    return jsonify(body), code


@ocimonitoring_bp.route("/disconnect", methods=["POST", "DELETE"])
@require_permission("admin", "access")  # setting it up is an admin's, and so is taking it down
def disconnect(user_id):
    body, code = connection.disconnect(user_id, SOURCE)
    return jsonify(body), code


def subscription_url(webhook_url: str, secret: str) -> str:
    """The URL Oracle's subscription takes, with the user name and password in it."""
    parts = urlsplit(webhook_url)
    return f"{parts.scheme}://{WEBHOOK_USERNAME}:{quote(secret, safe='')}@{parts.netloc}{parts.path}"


@ocimonitoring_bp.route("/webhook-url", methods=["GET"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def get_webhook_url(user_id):
    """The subscription URL, which carries the basic-auth password.

    Write permission: whoever holds the password can post alerts.
    """
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    if not secret:
        return jsonify({"error": "Oracle Cloud Monitoring is not connected"}), 400
    url = connection.webhook_url(_base_url(), SOURCE, user_id)
    return jsonify({
        "webhookUrl": url,
        "username": WEBHOOK_USERNAME,
        "webhookSecret": secret,
        "subscriptionUrl": subscription_url(url, secret),
    })


@ocimonitoring_bp.route("/webhook-secret/rotate", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def rotate_webhook_secret(user_id):
    body, code = connection.rotate(user_id, SOURCE)
    return jsonify(body), code


@ocimonitoring_bp.route("/webhook/<user_id>", methods=["POST"])
def webhook(user_id: str):
    """Receive a delivery. No session: the basic-auth password is the credential."""
    if not connection.valid_user_id(user_id):
        return jsonify({"error": "user_id is required"}), 400
    authorization = request.headers.get("Authorization")
    if not authorization:
        # Oracle's first attempt: it sends the password only when challenged.
        return _challenge("Authentication required")
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        # 503, not 401: Notifications retries, and the alert is not lost.
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    # One answer for "not connected" and "wrong password": the URL alone must
    # not tell a caller whether a connection exists.
    if not basic_auth_matches(secret, authorization):
        logger.warning("[OCIMONITORING] Webhook rejected: bad credentials")
        connection.note_rejected(user_id, SOURCE)
        return _challenge("Invalid webhook credentials")
    # The subscription's confirmation request is the first that passes: it
    # shows the subscription points here with the right password.
    connection.mark_verified(user_id, SOURCE, secret)

    raw = connection.read_body(request.content_length, request.stream)
    if raw is None:
        return jsonify({"error": "Payload too large"}), 413
    payload = connection.json_object(raw)
    if payload is None:
        return jsonify({"error": "Invalid or missing JSON payload"}), 400
    try:
        if request.headers.get("X-OCI-NS-MessageType") == _CONFIRMATION or "ConfirmationURL" in payload:
            confirm_subscription.delay(payload.get("ConfirmationURL"))
        else:
            # The member who connected the source, not whoever the URL names.
            process_ocimonitoring_alert.delay(payload, user_id=connection.owner(user_id, SOURCE))
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    except Exception:
        # 503 so Notifications retries the delivery; the delivery key makes that safe.
        logger.exception("[OCIMONITORING] Failed to enqueue a delivery")
        return jsonify({"error": "could not enqueue webhook for processing"}), 503
    return jsonify({"received": True}), 200
