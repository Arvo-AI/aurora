"""Vercel as an alert source.

Vercel signs every delivery: the ``x-vercel-signature`` header is the HMAC-SHA1
of the raw request body under the secret Vercel shows once, when the webhook is
created. The user pastes that secret into Aurora, and a request whose signature
does not match is refused before its body is parsed.
"""

import logging

from flask import Blueprint, jsonify, request

from routes.vercel.tasks import PROVIDER, process_vercel_event
from services.alert_sources import connection, vercel_access
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.web.webhook_signature import verify_webhook_signature

logger = logging.getLogger(__name__)

vercel_bp = Blueprint("vercel", __name__)

SOURCE = connection.WebhookSource(provider=PROVIDER, display_name="Vercel", platform_signs=True)
SIGNATURE_HEADER = "x-vercel-signature"


def _base_url() -> str:
    return external_backend_url() or request.host_url.rstrip("/")


@vercel_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    body, code = connection.status(user_id, SOURCE, investigation=vercel_access.investigation)
    return jsonify(body), code


@vercel_bp.route("/connect", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def connect(user_id):
    """Store the signing secret Vercel showed when the webhook was created."""
    data = request.get_json(silent=True)
    signing_secret = data.get("signingSecret") if isinstance(data, dict) else None
    body, code = connection.connect(user_id, SOURCE, signing_secret=signing_secret)
    return jsonify(body), code


@vercel_bp.route("/access-token", methods=["POST"])
@require_permission("connectors", "write")
def save_access_token(user_id):
    """Store an access token for investigations. Alerts do not need one."""
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    body, code = vercel_access.save(user_id, SOURCE, data.get("accessToken"), data.get("team"))
    return jsonify(body), code


@vercel_bp.route("/access-token", methods=["DELETE"])
@require_permission("connectors", "write")
def remove_access_token(user_id):
    body, code = vercel_access.remove(user_id, SOURCE)
    return jsonify(body), code


@vercel_bp.route("/disconnect", methods=["POST", "DELETE"])
@require_permission("admin", "access")  # setting it up is an admin's, and so is taking it down
def disconnect(user_id):
    body, code = connection.disconnect(user_id, SOURCE)
    return jsonify(body), code


@vercel_bp.route("/webhook-url", methods=["GET"])
@require_permission("connectors", "read")
def get_webhook_url(user_id):
    """The URL to give Vercel. It carries no secret: the URL is needed before
    Vercel has issued one, and Vercel's secret is never sent back."""
    return jsonify({"webhookUrl": connection.webhook_url(_base_url(), SOURCE, user_id)})


@vercel_bp.route("/webhook/<user_id>", methods=["POST"])
def webhook(user_id: str):
    """Receive a delivery. No session: the signature is the credential."""
    if not connection.valid_user_id(user_id):
        return jsonify({"error": "user_id is required"}), 400
    raw = connection.read_body(request.content_length, request.stream)
    if raw is None:
        return jsonify({"error": "Payload too large"}), 413
    try:
        secret = connection.secret_of(connection.stored(user_id, SOURCE))
    except connection.StoreUnavailable:
        # 503, not 401: Vercel retries, and the alert is not lost.
        return jsonify(connection.unavailable(SOURCE)[0]), 503
    if not secret or not verify_webhook_signature(
        raw, request.headers.get(SIGNATURE_HEADER, ""), secret, digest="sha1",
    ):
        logger.warning("[VERCEL] Webhook rejected: bad or missing signature")
        connection.note_rejected(user_id, SOURCE)
        return jsonify({"error": "Invalid webhook signature"}), 401
    connection.mark_verified(user_id, SOURCE, secret)

    # The bytes that were verified are the bytes that are parsed.
    payload = connection.json_object(raw)
    if payload is None:
        return jsonify({"error": "Invalid or missing JSON payload"}), 400
    try:
        # The member who connected the source, not whoever the URL names.
        investigated_as = connection.owner(user_id, SOURCE)
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503

    try:
        process_vercel_event.delay(payload, user_id=investigated_as)
    except Exception:
        logger.exception("[VERCEL] Failed to enqueue an event")
        return jsonify({"error": "could not enqueue webhook for processing"}), 503
    return jsonify({"received": True}), 200
