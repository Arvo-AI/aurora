"""
CloudWatch Alarm Routes — receives SNS alarm notifications and manages
the CloudWatch connection record for each Aurora user.

AWS SNS delivers CloudWatch alarm state changes as HTTP POSTs containing
either a subscription-confirmation message or an alarm-state-change notification
wrapped in an SNS envelope. This route handles both cases.

Webhook URL format: /aws/cloudwatch/webhook/<user_id>?code=<setup code>
The setup code is only needed to approve a topic; a topic that is already
approved keeps delivering to the older address without one.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import string
from contextlib import contextmanager
from typing import Tuple
from urllib.parse import urlparse, urlunparse

from flask import Blueprint, jsonify, request

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from routes.aws.cloudwatch_tasks import process_cloudwatch_alarm
from utils.auth.rbac_decorators import require_permission
from utils.web.public_url import external_backend_url
from utils.auth.stateless_auth import validate_user_exists, set_rls_context
from utils.auth.token_management import store_tokens_in_db, get_token_data
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

cloudwatch_bp = Blueprint("cloudwatch", __name__)

# SNS message types
_SNS_TYPE_HEADER = "x-amz-sns-message-type"
_SNS_SUBSCRIPTION_CONFIRMATION = "SubscriptionConfirmation"
_SNS_NOTIFICATION = "Notification"

# AWS SNS hostname pattern — prevents SSRF by ensuring we only communicate with
# legitimate Amazon-owned endpoints (includes China regions).
_SNS_HOSTNAME_PATTERN = re.compile(
    r"^sns\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$"
)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _is_valid_sns_url(url: str) -> bool:
    """Verify a SubscribeURL is a legitimate AWS SNS endpoint (SSRF prevention).

    Defense-in-depth: parsed URL structural validation ensures only HTTPS
    requests to genuine SNS hostnames are issued.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if parsed.username or parsed.password:
        return False
    hostname = parsed.hostname or ""
    if not _SNS_HOSTNAME_PATTERN.match(hostname):
        return False
    if parsed.fragment:
        return False
    return True


# Cache fetched/parsed certificates with TTL to avoid re-downloading per message
# while ensuring rotated certs are eventually refreshed.
_CERT_CACHE_TTL = 3600  # 1 hour
_CERT_CACHE_MAX_SIZE = 32
_cert_cache: dict = {}  # url -> (cert, timestamp)


def _sanitize_signing_cert_url(url: str) -> tuple[str, str] | None:
    """Validate SigningCertURL and extract (hostname, path) for safe reconstruction.

    Returns validated (hostname, path) tuple on success, or None if validation fails.
    Prevents SSRF by only extracting parts that pass the allowlist — the caller
    reconstructs the URL from a hardcoded template.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    hostname = parsed.hostname or ""
    if not _SNS_HOSTNAME_PATTERN.match(hostname):
        return None
    path = parsed.path or ""
    if not path.endswith(".pem"):
        return None
    if len(path) > 256:
        return None
    allowed = set(string.ascii_letters + string.digits + "._/-")
    if not path.startswith("/") or not all(c in allowed for c in path):
        return None
    return (hostname, path)


def _get_sns_certificate(hostname: str, path: str):
    """Fetch and parse the X.509 certificate from a validated SNS endpoint."""
    import time as _time

    safe_url = f"https://{hostname}{path}"
    cached = _cert_cache.get(safe_url)
    if cached:
        cert, ts = cached
        if _time.monotonic() - ts < _CERT_CACHE_TTL:
            return cert

    import urllib.request
    with urllib.request.urlopen(safe_url, timeout=10) as resp:  # noqa: S310
        pem_data = resp.read()

    cert = x509.load_pem_x509_certificate(pem_data)

    if len(_cert_cache) >= _CERT_CACHE_MAX_SIZE:
        _cert_cache.clear()
    _cert_cache[safe_url] = (cert, _time.monotonic())
    return cert


def _build_sns_string_to_sign(message: dict) -> str:
    """Build the canonical string-to-sign for SNS message verification.

    AWS SNS signing uses a specific set of fields in alphabetical order,
    depending on the message type.
    """
    msg_type = message.get("Type", "")

    if msg_type == "Notification":
        fields = ["Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"]
    else:
        fields = ["Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"]

    pairs = []
    for field in fields:
        value = message.get(field)
        if value is not None:
            pairs.append(f"{field}\n{value}\n")

    return "".join(pairs)


def _verify_sns_signature(message: dict) -> bool:
    """Verify the cryptographic signature of an SNS message.

    Returns True if the signature is valid, False otherwise.
    """
    cert_url = message.get("SigningCertURL") or message.get("SigningCertUrl") or ""
    signature_b64 = message.get("Signature") or ""
    signature_version = message.get("SignatureVersion", "1")

    if not cert_url or not signature_b64:
        return False

    safe_cert_url = _sanitize_signing_cert_url(cert_url)
    if not safe_cert_url:
        logger.warning("[CLOUDWATCH] Invalid SigningCertURL: rejected")
        return False

    try:
        cert = _get_sns_certificate(*safe_cert_url)
        signature = base64.b64decode(signature_b64)
        string_to_sign = _build_sns_string_to_sign(message)

        public_key = cert.public_key()

        if signature_version == "2":
            public_key.verify(
                signature,
                string_to_sign.encode("utf-8"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        else:
            # AWS SNS SignatureVersion 1 mandates SHA1 for verification — not a design choice.
            public_key.verify(  # nosec B303
                signature,
                string_to_sign.encode("utf-8"),
                padding.PKCS1v15(),
                hashes.SHA1(),  # NOSONAR — AWS protocol-mandated, signature verification only
            )

        return True
    except Exception as exc:
        logger.warning("[CLOUDWATCH] SNS signature verification failed: %s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _has_cloudwatch_row(user_id: str, *, raise_on_error: bool = False) -> Tuple[bool, bool]:
    """Return (row_exists, is_active) for the user's CloudWatch token row."""
    try:
        from utils.db.org_scope import resolve_org, org_read_predicate
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[CLOUDWATCH:has_row]")
                cursor.execute(
                    f"SELECT is_active FROM user_tokens "
                    f"WHERE {predicate} AND provider = 'cloudwatch' "
                    f"ORDER BY is_active DESC LIMIT 1",
                    (*pred_params,),
                )
                row = cursor.fetchone()
                if row is None:
                    return False, False
                return True, bool(row[0])
    except Exception:
        logger.exception("[CLOUDWATCH] Failed to check user_tokens row")
        if raise_on_error:
            raise
        return False, False


def _set_cloudwatch_active(user_id: str, active: bool) -> bool:
    """Flip is_active on the existing CloudWatch user_tokens row."""
    try:
        from utils.db.org_scope import resolve_org, org_read_predicate
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[CLOUDWATCH:set_active]")
                cursor.execute(
                    f"UPDATE user_tokens SET is_active = %s, timestamp = CURRENT_TIMESTAMP "
                    f"WHERE {predicate} AND provider = 'cloudwatch'",
                    (active, *pred_params),
                )
                updated = cursor.rowcount > 0
            conn.commit()
            return updated
    except Exception:
        logger.exception("[CLOUDWATCH] Failed to set is_active=%s", active)
        return False


# ---------------------------------------------------------------------------
# TopicArn binding helpers
# ---------------------------------------------------------------------------

@contextmanager
def _cloudwatch_setup_lock(user_id: str):
    """Serialize changes to the org's CloudWatch connection, including its first SNS delivery."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        org_id = set_rls_context(cursor, conn, user_id, log_prefix="[CLOUDWATCH:setup]")
        if not org_id:
            raise RuntimeError("Could not resolve CloudWatch connection owner")
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"cloudwatch-setup:{org_id}",),
        )
        yield


def _read_cloudwatch_binding(user_id: str, *, fresh: bool = False) -> tuple[bool, dict | None]:
    """Return whether the row exists and its binding. None means explicitly disabled."""
    exists, active = _has_cloudwatch_row(user_id, raise_on_error=True)
    if not exists:
        return False, {}
    if not active:
        return True, None
    return True, get_token_data(user_id, "cloudwatch", raise_on_error=True, fresh=fresh) or {}


def _setup_code(owner_id: str) -> str:
    """Proof that a webhook URL was issued by this install. An SNS signature only proves AWS sent it."""
    key = os.environ.get("FLASK_SECRET_KEY", "")
    if not key:
        raise RuntimeError("FLASK_SECRET_KEY is required to issue a CloudWatch webhook URL")
    return hmac.new(key.encode(), f"cloudwatch-webhook:{owner_id}".encode(), hashlib.sha256).hexdigest()


def _bind_delivery(user_id: str, topic_arn: str, notification_id: str | None, setup_code: str) -> dict | None:
    _, binding = _read_cloudwatch_binding(user_id)
    if binding is None or binding.get("approved_topic_arn"):
        return binding
    if not hmac.compare_digest(_setup_code(user_id).encode(), setup_code.encode()):
        # The cached copy may predate an approval, and an approved topic needs no code.
        _, binding = _read_cloudwatch_binding(user_id, fresh=True)
        if binding is None or binding.get("approved_topic_arn"):
            return binding
        logger.warning(
            "[CLOUDWATCH] Refused a new SNS topic for user %s: the webhook URL has no valid setup code. "
            "Subscribe the topic again with the URL shown in Aurora.", sanitize(user_id),
        )
        return binding

    # A different notification, subscription confirmation or manual connect may
    # have finished setup since the first read. Only the creator marks its ID.
    # The cached copy may predate that, so it is not used here.
    with _cloudwatch_setup_lock(user_id):
        exists, binding = _read_cloudwatch_binding(user_id, fresh=True)
        if binding is None or binding.get("approved_topic_arn"):
            return binding
        binding["approved_topic_arn"] = topic_arn
        if not exists and notification_id:
            binding["setup_notification_id"] = notification_id
        store_tokens_in_db(user_id, binding, "cloudwatch")
        saved = get_token_data(user_id, "cloudwatch", raise_on_error=True) or {}
        if saved != binding:
            raise RuntimeError("CloudWatch setup binding could not be verified after saving")
        return saved


# ---------------------------------------------------------------------------
# Webhook helpers
# ---------------------------------------------------------------------------

def _handle_subscription_confirmation(sns_message: dict, user_id: str):
    """Process SNS SubscriptionConfirmation by visiting the SubscribeURL.

    SSRF mitigation: _is_valid_sns_url() enforces that the URL is an HTTPS
    endpoint on sns.<region>.amazonaws.com(.cn) with no embedded credentials,
    fragments, or suspicious path components. We additionally reconstruct the
    URL from its parsed components to neutralize any encoding tricks.
    """
    subscribe_url = sns_message.get("SubscribeURL") or ""
    if subscribe_url and _is_valid_sns_url(subscribe_url):
        import urllib.request
        parsed = urlparse(subscribe_url)
        safe_url = urlunparse((parsed.scheme, parsed.hostname, parsed.path, "", parsed.query, ""))
        try:
            with urllib.request.urlopen(safe_url, timeout=10) as resp:  # noqa: S310
                status_code = int(resp.status)
                logger.info(
                    "[CLOUDWATCH] Auto-confirmed SNS subscription for user %s (status=%d)",
                    sanitize(user_id), status_code,
                )
        except Exception as exc:
            logger.warning(
                "[CLOUDWATCH] Failed to confirm SNS subscription for user %s: %s",
                sanitize(user_id), type(exc).__name__,
            )
    elif subscribe_url:
        logger.warning(
            "[CLOUDWATCH] Rejected non-SNS SubscribeURL for user %s",
            sanitize(user_id),
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@cloudwatch_bp.route("/aws/cloudwatch/status", methods=["GET"])
@require_permission("connectors", "read")
def status(user_id):
    """Return whether the CloudWatch integration is active for this user."""
    row_exists, is_active = _has_cloudwatch_row(user_id)
    if not row_exists or not is_active:
        return jsonify({"connected": False})
    return jsonify({"connected": True})


@cloudwatch_bp.route("/aws/cloudwatch/connect", methods=["POST"])
@require_permission("connectors", "write")
def connect(user_id):
    """Activate (or create) the CloudWatch connection record."""
    try:
        with _cloudwatch_setup_lock(user_id):
            row_exists, is_active = _has_cloudwatch_row(user_id, raise_on_error=True)
            if row_exists and is_active:
                return jsonify({"success": True, "message": "Already connected"}), 200
            if row_exists:
                if _set_cloudwatch_active(user_id, True):
                    logger.info("[CLOUDWATCH] Re-activated for user %s", sanitize(user_id))
                    return jsonify({"success": True, "message": "CloudWatch re-activated"}), 200
                return jsonify({"error": "Failed to activate CloudWatch"}), 500
            store_tokens_in_db(user_id, {}, "cloudwatch")
            logger.info("[CLOUDWATCH] Connected for user %s", sanitize(user_id))
            return jsonify({"success": True, "message": "CloudWatch connected"}), 200
    except Exception:
        logger.exception("[CLOUDWATCH] Failed to connect")
        return jsonify({"error": "Failed to connect CloudWatch"}), 500


@cloudwatch_bp.route("/aws/cloudwatch/disconnect", methods=["POST", "DELETE"])
@require_permission("connectors", "write")
def disconnect(user_id):
    """Deactivate (but retain) the CloudWatch connection record."""
    try:
        with _cloudwatch_setup_lock(user_id):
            row_exists, is_active = _has_cloudwatch_row(user_id, raise_on_error=True)
            if not row_exists:
                return jsonify({"success": True, "message": "No connection to disconnect"}), 200
            if not is_active:
                return jsonify({"success": True, "message": "Already disconnected"}), 200
            if _set_cloudwatch_active(user_id, False):
                logger.info("[CLOUDWATCH] Disconnected for user %s", sanitize(user_id))
                return jsonify({"success": True, "message": "CloudWatch disconnected successfully"}), 200
            return jsonify({"error": "Failed to disconnect CloudWatch"}), 500
    except Exception:
        logger.exception("[CLOUDWATCH] Failed to disconnect")
        return jsonify({"error": "Failed to disconnect CloudWatch"}), 500


@cloudwatch_bp.route("/aws/cloudwatch/webhook-url", methods=["GET"])
@require_permission("connectors", "write")  # the URL carries the setup code
def get_webhook_url(user_id):
    """Return the SNS subscription URL the user should configure in AWS."""
    from utils.secrets.secret_ref_utils import get_token_owner_id
    webhook_owner_id = get_token_owner_id(user_id, "cloudwatch")

    base_url = external_backend_url()

    try:
        setup_code = _setup_code(webhook_owner_id)
    except RuntimeError:
        logger.exception("[CLOUDWATCH] Could not issue a webhook URL")
        return jsonify({"error": "FLASK_SECRET_KEY is not set on the Aurora server"}), 503

    webhook_url = f"{base_url}/aws/cloudwatch/webhook/{webhook_owner_id}?code={setup_code}"

    return jsonify({
        "webhookUrl": webhook_url,
    })


def _parse_notification_payload(sns_message: dict) -> dict:
    """Extract the alarm payload from an SNS notification envelope."""
    raw_message = sns_message.get("Message")
    try:
        value = json.loads(raw_message)
    except (TypeError, ValueError):
        value = raw_message
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        # Pass alert content only. SNS also includes subscription management URLs.
        return {"Type": "Notification", "Subject": sns_message.get("Subject"), "Message": value}
    return {"unsupported_message": value}


@cloudwatch_bp.route("/aws/cloudwatch/webhook/<user_id>", methods=["POST"])
def cloudwatch_alarm_webhook(user_id: str):
    """Receive SNS alarm notifications from CloudWatch for a specific user.

    Handles two SNS message types:
    - SubscriptionConfirmation: visit the SubscribeURL to confirm the subscription.
    - Notification: parse the CloudWatch alarm payload and process it.

    Auto-creates the connection record on first-ever notification. If the user
    has explicitly disabled the connection, webhooks are acknowledged but skipped.
    """
    if not validate_user_exists(user_id):
        return jsonify({"error": "Unknown user"}), 404

    body = request.get_data(as_text=True)
    try:
        sns_message = json.loads(body)
    except Exception:
        logger.warning("[CLOUDWATCH] Could not parse webhook body for user %s", sanitize(user_id))
        return jsonify({"error": "Invalid JSON body"}), 400

    if not _verify_sns_signature(sns_message):
        logger.warning(
            "[CLOUDWATCH] SNS signature verification failed for user %s", sanitize(user_id)
        )
        return jsonify({"error": "Invalid SNS signature"}), 403

    sns_type = sns_message.get("Type") or request.headers.get(_SNS_TYPE_HEADER) or ""
    is_notification = sns_type in (_SNS_NOTIFICATION, "")
    topic_arn = sns_message.get("TopicArn")
    if not topic_arn:
        return jsonify({"error": "TopicArn not authorized"}), 403
    message_id = sns_message.get("MessageId")
    if is_notification and not message_id:
        return jsonify({"error": "Missing SNS MessageId"}), 400

    try:
        binding = _bind_delivery(user_id, topic_arn, message_id if is_notification else None, request.args.get("code", ""))
    except Exception:
        logger.exception("[CLOUDWATCH] Could not verify the saved SNS topic for user %s", sanitize(user_id))
        return jsonify({"error": "CloudWatch connection unavailable"}), 503

    if binding is None:
        return jsonify({"received": True, "skipped": True, "reason": "connection_disabled"})
    if binding.get("approved_topic_arn") != topic_arn:
        return jsonify({"error": "TopicArn not authorized"}), 403

    if sns_type == _SNS_SUBSCRIPTION_CONFIRMATION:
        _handle_subscription_confirmation(sns_message, user_id)
        return jsonify({"received": True, "type": "subscription_confirmed"})

    if not is_notification:
        logger.info(
            "[CLOUDWATCH] Unknown SNS type=%s for user %s, ignoring", sns_type, sanitize(user_id)
        )
        return jsonify({"received": True})

    payload = _parse_notification_payload(sns_message)

    alarm_name = payload.get("AlarmName") or "unknown"
    state_value = payload.get("NewStateValue") or payload.get("state_value") or "unknown"
    logger.info(
        "[CLOUDWATCH] Received alarm webhook for user %s: %s (state=%s)",
        sanitize(user_id), sanitize(alarm_name), sanitize(state_value),
    )

    metadata = {
        "topic_arn": topic_arn,
        "published_at": sns_message.get("Timestamp"),
        "sns_message_id": message_id,
    }

    skip_rca = message_id == binding.get("setup_notification_id")
    process_cloudwatch_alarm.delay(payload, metadata, user_id, skip_rca=skip_rca)

    return jsonify({"received": True})
