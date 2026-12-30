"""Railway as an alert source.

Railway does not sign its webhooks. Its own advice is a secret in a custom
header, so Aurora mints one at connect time, the user adds it to the webhook as
``Authorization: Bearer <secret>``, and every request is checked against it.
"""

import logging

from flask import Blueprint, jsonify, request

from routes.railway.tasks import PROVIDER, process_railway_event
from services.alert_sources import connection, railway_access
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.web.webhook_secrets import WEBHOOK_SECRET_HEADER, secret_matches

logger = logging.getLogger(__name__)

railway_bp = Blueprint("railway", __name__)

SOURCE = connection.WebhookSource(provider=PROVIDER, display_name="Railway")


def _base_url() -> str:
    return external_backend_url() or request.host_url.rstrip("/")


@railway_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    body, code = connection.status(user_id, SOURCE, investigation=railway_access.investigation)
    return jsonify(body), code


@railway_bp.route("/connect", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def connect(user_id):
    body, code = connection.connect(user_id, SOURCE)
    return jsonify(body), code


@railway_bp.route("/access-token", methods=["POST"])
@require_permission("connectors", "write")
def save_access_token(user_id):
    """Store an access token for investigations. Alerts do not need one."""
    data = request.get_json(silent=True)
    body, code = railway_access.save(user_id, SOURCE, data.get("accessToken") if isinstance(data, dict) else None)
    return jsonify(body), code


@railway_bp.route("/access-token", methods=["DELETE"])
@require_permission("connectors", "write")
def remove_access_token(user_id):
    body, code = railway_access.remove(user_id, SOURCE)
    return jsonify(body), code


@railway_bp.route("/disconnect", methods=["POST", "DELETE"])
@require_permission("admin", "access")  # setting it up is an admin's, and so is taking it down
def disconnect(user_id):
    body, code = connection.disconnect(user_id, SOURCE)
    return jsonify(body), code


@railway_bp.route("/webhook-url", methods=["GET"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def get_webhook_url(user_id):
    """The URL and the header to add to the Railway webhook.

    Admins only: the response carries the secret, and whoever holds it can post
    alerts that are investigated with the access of the member who connected it.
    """
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    if not secret:
        return jsonify({"error": "Railway is not connected"}), 400
    return jsonify({
        "webhookUrl": connection.webhook_url(_base_url(), SOURCE, user_id),
        "headerName": "Authorization",
        "headerValue": f"Bearer {secret}",
        "webhookSecret": secret,
    })


@railway_bp.route("/webhook-secret/rotate", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def rotate_webhook_secret(user_id):
    body, code = connection.rotate(user_id, SOURCE)
    return jsonify(body), code


@railway_bp.route("/webhook/<user_id>", methods=["POST"])
def webhook(user_id: str):
    """Receive a delivery. No session: the secret header is the credential."""
    if not connection.valid_user_id(user_id):
        return jsonify({"error": "user_id is required"}), 400
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        # 503, not 401: the platform retries, and the alert is not lost.
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    if not secret_matches(
        secret, request.headers.get(WEBHOOK_SECRET_HEADER), request.headers.get("Authorization"),
    ):
        logger.warning("[RAILWAY] Webhook rejected: bad or missing secret")
        connection.note_rejected(user_id, SOURCE)
        return jsonify({"error": "Invalid webhook secret"}), 401
    # Here, not in the task: Railway's "Test Webhook" sends a sample the task
    # may not open anything for, and it is the request that shows the header
    # is set up.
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
        process_railway_event.delay(payload, user_id=investigated_as)
    except Exception:
        # Not 2xx or 3xx, so Railway retries; the content key makes that safe.
        logger.exception("[RAILWAY] Failed to enqueue an event")
        return jsonify({"error": "could not enqueue webhook for processing"}), 503
    return jsonify({"received": True}), 200
