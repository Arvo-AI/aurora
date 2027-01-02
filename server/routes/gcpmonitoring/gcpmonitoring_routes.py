"""Google Cloud Monitoring as an alert source.

Monitoring cannot sign a webhook. It can send HTTP basic auth, so the
notification channel is given a password that Aurora mints at connect time and
every request is checked against it. The channel's other option, a token in
the URL's query string, is not used: URLs are written to access logs.
"""

import logging

from flask import Blueprint, jsonify, request

from routes.gcpmonitoring.tasks import PROVIDER, process_gcpmonitoring_alert
from services.alert_sources import connection
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.web.webhook_secrets import basic_auth_matches

logger = logging.getLogger(__name__)

gcpmonitoring_bp = Blueprint("gcpmonitoring", __name__)

SOURCE = connection.WebhookSource(provider=PROVIDER, display_name="Google Cloud Monitoring")
# Basic auth needs a user name; it identifies nothing and is not checked.
WEBHOOK_USERNAME = "aurora"


def _base_url() -> str:
    return external_backend_url() or request.host_url.rstrip("/")


@gcpmonitoring_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    body, code = connection.status(user_id, SOURCE, investigation=_investigation)
    return jsonify(body), code


def _investigation(user_id, _creds):
    """The alert only says what fired. Reading the project's logs and resources
    is done with the Google Cloud connector, which is connected separately."""
    from utils.auth.stateless_auth import get_connected_providers

    return {"ready": "gcp" in get_connected_providers(user_id)}


@gcpmonitoring_bp.route("/connect", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def connect(user_id):
    body, code = connection.connect(user_id, SOURCE)
    return jsonify(body), code


@gcpmonitoring_bp.route("/disconnect", methods=["POST", "DELETE"])
@require_permission("admin", "access")  # setting it up is an admin's, and so is taking it down
def disconnect(user_id):
    body, code = connection.disconnect(user_id, SOURCE)
    return jsonify(body), code


@gcpmonitoring_bp.route("/webhook-url", methods=["GET"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def get_webhook_url(user_id):
    """The URL and basic-auth password for the notification channel.

    Admins only: the response carries the secret, and whoever holds it can post
    alerts that are investigated with the access of the member who connected it.
    """
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    if not secret:
        return jsonify({"error": "Google Cloud Monitoring is not connected"}), 400
    return jsonify({
        "webhookUrl": connection.webhook_url(_base_url(), SOURCE, user_id),
        "username": WEBHOOK_USERNAME,
        "webhookSecret": secret,
    })


@gcpmonitoring_bp.route("/webhook-secret/rotate", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def rotate_webhook_secret(user_id):
    body, code = connection.rotate(user_id, SOURCE)
    return jsonify(body), code


@gcpmonitoring_bp.route("/webhook/<user_id>", methods=["POST"])
def webhook(user_id: str):
    """Receive a notification. No session: the basic-auth password is the credential."""
    if not connection.valid_user_id(user_id):
        return jsonify({"error": "user_id is required"}), 400
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        # 503, not 401: the platform retries, and the alert is not lost.
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    # One answer for "not connected" and "wrong password": the URL alone must
    # not tell a caller whether a connection exists.
    if not basic_auth_matches(secret, request.headers.get("Authorization")):
        logger.warning("[GCPMONITORING] Webhook rejected: bad or missing credentials")
        connection.note_rejected(user_id, SOURCE)
        return jsonify({"error": "Invalid webhook credentials"}), 401
    # Here, not in the task: the channel's "Test connection" request is dropped
    # there, and it is the request that shows the channel is set up.
    connection.mark_verified(user_id, SOURCE, secret)

    raw = connection.read_body(request.content_length, request.stream)
    if raw is None:
        return jsonify({"error": "Payload too large"}), 413
    payload = connection.json_object(raw)
    if payload is None:
        return jsonify({"error": "Invalid or missing JSON payload"}), 400
    try:
        # The member who connected the source, not whoever the URL names.
        investigated_as = connection.owner(user_id, SOURCE)
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503

    try:
        process_gcpmonitoring_alert.delay(payload, user_id=investigated_as)
    except Exception:
        # 503 so Monitoring retries the delivery; the delivery key makes that safe.
        logger.exception("[GCPMONITORING] Failed to enqueue a notification")
        return jsonify({"error": "could not enqueue webhook for processing"}), 503
    return jsonify({"received": True}), 200
