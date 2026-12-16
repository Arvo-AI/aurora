"""Oracle Cloud (OCI) API routes: connect, status, disconnect.

The private key (re-serialised, unencrypted PKCS#8) is stored in Vault only. No
response contains it or the passphrase.
"""

import logging

from flask import jsonify, request

from routes.oci import oci_bp
from connectors.oci_connector import service
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import resolve_org_id
from utils.auth.token_management import get_token_data, store_tokens_in_db
from utils.secrets.secret_ref_utils import delete_user_secret, get_token_owner_id
from utils.web.limiter_ext import limiter

logger = logging.getLogger(__name__)

PROVIDER = "oci"
MAX_BODY_BYTES = 64 * 1024
POLICY_RULE_ADDED = "A read-only Oracle Cloud rule was added to your organization's command policy."
# The shared delete removes the connection's row even when the secrets store
# refused to delete the key, and a second attempt then finds nothing to do.
KEY_NOT_REMOVED = (
    "Oracle Cloud was disconnected, but the stored key could not be removed from Aurora's secrets "
    "store. Delete the API key in the Oracle console now, and tell your Aurora administrator."
)
POLICY_RULE_FAILED = (
    "Aurora could not add its read-only oci rule to your organization's command policy. If oci "
    "commands are refused by policy, re-apply a template or add the rule in Settings > Security."
)


def _policy_note(user_id: str) -> list:
    """Add the read-only oci rule to the org's command policy; what to tell the user about it.

    A failure never fails the connect: the key is already stored.
    """
    try:
        from utils.auth.command_policy import ensure_oci_read_rule
        return [POLICY_RULE_ADDED] if ensure_oci_read_rule(user_id) else []
    except Exception as e:
        logger.warning("[OCI] could not add the command policy rule for user %s: %s",
                       user_id, type(e).__name__)
        return [POLICY_RULE_FAILED]


@oci_bp.route('/oci/connect', methods=['POST'])
@limiter.limit("5 per minute;30 per hour")
@require_permission("connectors", "write")
def oci_connect(user_id):
    """Validate an OCI API signing key, prove it against Oracle, and store it."""
    try:
        if (request.content_length or 0) > MAX_BODY_BYTES:
            return jsonify({"error": "The request is too large."}), 413
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "The request body must be a JSON object."}), 400
        status, payload, blob = service.connect(body)
        if blob is None:
            return jsonify(payload), status
        # The Vault secret name embeds the member who owns the stored row, and the
        # (org, provider) upsert keeps that row's user. Storing under the owner
        # overwrites that one secret in place, so a reconnect by another member
        # replaces the key instead of adding a second one. A lookup that fails
        # stops the connect: a guess at the owner would strand the old key. The
        # org is the one this request was authorized for: left to the lookup or
        # the store, it comes from a cache that can lag a move between orgs.
        org_id = resolve_org_id(user_id)
        owner = get_token_owner_id(user_id, PROVIDER, org_id=org_id)
        store_tokens_in_db(owner, blob, PROVIDER, org_id=org_id, schedule_prediscovery=False)
        payload["notes"] += _policy_note(user_id)
        logger.info("[OCI] connected for user %s, region %s", user_id, blob["region"])
        return jsonify(payload), 200
    except Exception as e:
        # No traceback: this exception's text may quote the request, which holds the key.
        logger.error("[OCI] connect error for user %s: %s", user_id, type(e).__name__)  # NOSONAR
        return jsonify({"error": "Failed to connect Oracle Cloud. Please try again."}), 500


@oci_bp.route('/oci/status', methods=['GET'])
@limiter.limit("60 per minute")
@require_permission("connectors", "read")
def oci_status(user_id):
    try:
        return jsonify(service.status_payload(get_token_data(user_id, PROVIDER))), 200
    except Exception:
        logger.exception("[OCI] status error for user %s", user_id)
        return jsonify(service.status_payload(None)), 200


@oci_bp.route('/oci/disconnect', methods=['POST'])
@limiter.limit("10 per minute")
@require_permission("connectors", "write")
def oci_disconnect(user_id):
    """Remove the stored key. Idempotent: nothing stored is a success too."""
    try:
        success, rows = delete_user_secret(user_id, PROVIDER)
        if not success:
            logger.error("[OCI] disconnect for user %s did not remove every stored credential", user_id)
            return jsonify({"error": KEY_NOT_REMOVED if rows else
                            "Oracle Cloud could not be disconnected. Please try again."}), 500
        logger.info("[OCI] disconnected for user %s", user_id)
        return jsonify({"success": True}), 200
    except Exception:
        logger.exception("[OCI] disconnect error for user %s", user_id)
        return jsonify({"error": "Failed to disconnect Oracle Cloud. Please try again."}), 500
