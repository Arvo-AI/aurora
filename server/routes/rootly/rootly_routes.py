"""Rootly as an alert source.

Rootly signs every delivery. The ``X-Rootly-Signature`` header is
``t=<timestamp>,v1=<signature>``, and the signature is the HMAC-SHA256 of the
timestamp followed directly by the raw request body, under the secret Rootly
shows once when the webhook is created. The user pastes that secret into Aurora,
and a request whose signature does not match is refused before its body is parsed.
"""

import logging

from flask import Blueprint, jsonify, request

from routes.rootly.tasks import PROVIDER, process_rootly_event, to_keep
from services.alert_sources import connection
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.web.webhook_signature import verify_webhook_signature

logger = logging.getLogger(__name__)

rootly_bp = Blueprint("rootly", __name__)

SOURCE = connection.WebhookSource(provider=PROVIDER, display_name="Rootly", platform_signs=True)
SIGNATURE_HEADER = "X-Rootly-Signature"


def _base_url() -> str:
    return external_backend_url() or request.host_url.rstrip("/")


def _signature_matches(raw: bytes, header: str, secret: str) -> bool:
    """Whether *header* signs *raw*.

    The timestamp's age is not checked. Repeating an old request does nothing:
    the event id is inside the signed body, and an event is acted on once. An
    age limit could refuse a genuine retry, which Rootly sends minutes later.
    """
    parts = {name: value for name, _, value in (part.strip().partition("=") for part in header.split(","))}
    timestamp = parts.get("t", "")
    return bool(timestamp) and verify_webhook_signature(timestamp.encode() + raw, parts.get("v1", ""), secret)


@rootly_bp.route("/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    body, code = connection.status(user_id, SOURCE)
    return jsonify(body), code


@rootly_bp.route("/connect", methods=["POST"])
@require_permission("admin", "access")  # whoever holds the secret posts alerts investigated as the owner
def connect(user_id):
    """Store the signing secret Rootly showed when the webhook was created."""
    data = request.get_json(silent=True)
    signing_secret = data.get("signingSecret") if isinstance(data, dict) else None
    body, code = connection.connect(user_id, SOURCE, signing_secret=signing_secret)
    return jsonify(body), code


@rootly_bp.route("/disconnect", methods=["POST", "DELETE"])
@require_permission("admin", "access")  # setting it up is an admin's, and so is taking it down
def disconnect(user_id):
    body, code = connection.disconnect(user_id, SOURCE)
    return jsonify(body), code


@rootly_bp.route("/webhook-url", methods=["GET"])
@require_permission("connectors", "read")
def get_webhook_url(user_id):
    """The URL to give Rootly. It carries no secret: the URL is needed before
    Rootly has issued one, and Rootly's secret is never sent back."""
    return jsonify({"webhookUrl": connection.webhook_url(_base_url(), SOURCE, user_id)})


@rootly_bp.route("/webhook/<user_id>", methods=["POST"])
def webhook(user_id: str):
    """Receive a delivery. No session: the signature is the credential."""
    raw, secret, refusal = connection.receive(user_id, SOURCE, request.content_length, request.stream)
    if refusal:
        return jsonify(refusal[0]), refusal[1]
    if not secret or not _signature_matches(raw, request.headers.get(SIGNATURE_HEADER, ""), secret):
        logger.warning("[ROOTLY] Webhook rejected: bad or missing signature")
        connection.note_rejected(user_id, SOURCE)
        return jsonify({"error": "Invalid webhook signature"}), 401
    connection.mark_verified(user_id, SOURCE, secret)

    # The bytes that were verified are the bytes that are parsed.
    payload = connection.json_object(raw)
    if payload is None:
        return jsonify({"error": "Invalid or missing JSON payload"}), 400

    # Rootly can be set to send every event it has. The ones Aurora has no use
    # for, private incidents among them, go no further than this.
    payload = to_keep(payload)
    if payload is None:
        return jsonify({"received": True}), 200

    try:
        # The member who connected the source, not whoever the URL names.
        investigated_as = connection.owner(user_id, SOURCE)
    except connection.StoreUnavailable:
        return jsonify(connection.unavailable(SOURCE)[0]), 503

    try:
        process_rootly_event.delay(payload, user_id=investigated_as)
    except Exception:
        logger.exception("[ROOTLY] Failed to enqueue an event")
        return jsonify({"error": "could not enqueue webhook for processing"}), 503
    return jsonify({"received": True}), 200
