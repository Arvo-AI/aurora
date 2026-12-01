"""Phone numbers that get incident texts (org-scoped).

A number is added in Settings and confirmed by texting a code to Aurora's
number from that phone: the person texts first, so Aurora never messages a
number nobody proved is theirs. The inbound side is in text_inbound.py.

rca_notification_phones is not row-level-security protected (see db_utils), so
every query here filters on org_id.
"""
import logging
import secrets
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from routes.audit_routes import record_audit_event
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request
from utils.db.connection_pool import db_pool
from utils.notifications.text_service import (
    aurora_number,
    confirm_instruction,
    is_text_configured,
    mask_phone,
    normalize_phone,
)

logger = logging.getLogger(__name__)

rca_phones_bp = Blueprint('rca_phones', __name__)
_LOG_PREFIX = "[RCAPhones]"

CODE_EXPIRATION_MINUTES = 15
MAX_PHONES_PER_ORG = 50


def _generate_code() -> str:
    return f"{secrets.randbelow(1000000):06d}"


def _get_org_id(user_id: str) -> str | None:
    """Resolve org_id from request header or DB lookup."""
    org_id = get_org_id_from_request()
    if org_id:
        return org_id
    from utils.auth.stateless_auth import get_org_id_for_user
    return get_org_id_for_user(user_id)


def _can_manage(user_id: str, org_id: str) -> bool:
    from utils.auth.enforcer import enforce_with_reload
    return enforce_with_reload(user_id, org_id, "rca_phones", "write")


def _confirm_step(phone: str, code: str) -> dict:
    """What Settings shows so the person can confirm the number is theirs."""
    return {
        "status": "success",
        "phone": phone,
        "code": code,
        "aurora_number": aurora_number(),
        "instruction": confirm_instruction(code),
        "expires_in_minutes": CODE_EXPIRATION_MINUTES,
    }


def _not_set_up():
    return jsonify({"error": "Text messaging is not set up on this Aurora install"}), 400


@rca_phones_bp.route('/api/rca-phones', methods=['GET'])
@require_permission("rca_phones", "read")
def list_rca_phones(user_id):
    """List the org's phone numbers. The full number and a pending code are
    shown only to people who may manage them."""
    try:
        org_id = _get_org_id(user_id)
        if not org_id:
            return jsonify({"error": "Could not resolve organization"}), 400
        manager = _can_manage(user_id, org_id)

        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, phone, is_verified, is_enabled, created_at, verified_at,
                           verification_code, verification_code_expires_at
                    FROM rca_notification_phones
                    WHERE org_id = %s
                    ORDER BY created_at DESC
                    """,
                    (org_id,),
                )
                rows = cursor.fetchall()

        now = datetime.now()
        phones = []
        for row in rows:
            pending = not row[2] and row[6] and row[7] and row[7] > now
            phones.append({
                "id": row[0],
                "phone": row[1] if manager else mask_phone(row[1]),
                "is_verified": bool(row[2]),
                "is_enabled": row[3] if row[3] is not None else True,
                "created_at": row[4].isoformat() if row[4] else None,
                "verified_at": row[5].isoformat() if row[5] else None,
                "confirm_code": row[6] if (manager and pending) else None,
            })
        return jsonify({
            "phones": phones,
            "configured": is_text_configured(),
            "aurora_number": aurora_number(),
        })

    except Exception:
        logger.exception("%s Error listing phone numbers", _LOG_PREFIX)
        return jsonify({"error": "Failed to retrieve phone numbers"}), 500


@rca_phones_bp.route('/api/rca-phones/add', methods=['POST'])
@require_permission("rca_phones", "write")
def add_rca_phone(user_id):
    """Add a phone number. It stays pending until its code is texted in."""
    data = request.get_json(silent=True) or {}
    phone = normalize_phone(data.get('phone'))
    if not phone:
        return jsonify({"error": "Enter a phone number with its country code, like +14155550123"}), 400
    if data.get('consent') is not True:
        return jsonify({"error": "Agree to receive texts at this number before adding it"}), 400
    if not is_text_configured():
        return _not_set_up()

    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": "Could not resolve organization"}), 400

    try:
        code = _generate_code()
        now = datetime.now()
        expires_at = now + timedelta(minutes=CODE_EXPIRATION_MINUTES)

        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, org_id, is_verified FROM rca_notification_phones WHERE phone = %s",
                    (phone,),
                )
                existing = cursor.fetchone()

                if existing and existing[1] != org_id:
                    # Says nothing about who has it: the number may belong to another organization.
                    return jsonify({"error": "This number cannot be added"}), 400
                if existing and existing[2]:
                    return jsonify({"error": "This number is already added and confirmed"}), 400

                if existing:
                    cursor.execute(
                        """
                        UPDATE rca_notification_phones
                        SET verification_code = %s, verification_code_expires_at = %s,
                            consented_at = %s, user_id = %s
                        WHERE id = %s AND org_id = %s
                        """,
                        (code, expires_at, now, user_id, existing[0], org_id),
                    )
                else:
                    cursor.execute(
                        "SELECT COUNT(*) FROM rca_notification_phones WHERE org_id = %s", (org_id,),
                    )
                    if cursor.fetchone()[0] >= MAX_PHONES_PER_ORG:
                        return jsonify({"error": "This organization has reached its limit of phone numbers"}), 400
                    cursor.execute(
                        """
                        INSERT INTO rca_notification_phones
                        (user_id, org_id, phone, verification_code, verification_code_expires_at, consented_at)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (user_id, org_id, phone, code, expires_at, now),
                    )
                conn.commit()

        logger.info("%s Phone number added, waiting for its code", _LOG_PREFIX)
        record_audit_event("", user_id, "add_notification_phone", "rca_phone", mask_phone(phone), {}, request)
        return jsonify(_confirm_step(phone, code))

    except Exception:
        logger.exception("%s Error adding phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to add phone number"}), 500


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>/code', methods=['POST'])
@require_permission("rca_phones", "write")
def new_code(user_id, phone_id: int):
    """A fresh code for a number that is still waiting to be confirmed."""
    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": "Could not resolve organization"}), 400
    if not is_text_configured():
        return _not_set_up()

    try:
        code = _generate_code()
        expires_at = datetime.now() + timedelta(minutes=CODE_EXPIRATION_MINUTES)
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE rca_notification_phones
                    SET verification_code = %s, verification_code_expires_at = %s
                    WHERE id = %s AND org_id = %s AND is_verified = FALSE
                    RETURNING phone
                    """,
                    (code, expires_at, phone_id, org_id),
                )
                row = cursor.fetchone()
                if not row:
                    return jsonify({"error": "Phone number not found or already confirmed"}), 404
                conn.commit()
        return jsonify(_confirm_step(row[0], code))

    except Exception:
        logger.exception("%s Error making a new code", _LOG_PREFIX)
        return jsonify({"error": "Failed to make a new code"}), 500


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>/toggle', methods=['POST'])
@require_permission("rca_phones", "write")
def toggle_rca_phone(user_id, phone_id: int):
    """Turn texts to a confirmed number on or off."""
    data = request.get_json(silent=True) or {}
    is_enabled = data.get('is_enabled')
    if not isinstance(is_enabled, bool):
        return jsonify({"error": "is_enabled field is required"}), 400

    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": "Could not resolve organization"}), 400

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE rca_notification_phones
                    SET is_enabled = %s
                    WHERE id = %s AND org_id = %s AND is_verified = TRUE
                    """,
                    (is_enabled, phone_id, org_id),
                )
                if cursor.rowcount == 0:
                    return jsonify({"error": "Phone number not found or not confirmed"}), 404
                conn.commit()

        record_audit_event("", user_id, "toggle_notification_phone", "rca_phone", str(phone_id),
                           {"is_enabled": is_enabled}, request)
        return jsonify({"status": "success"})

    except Exception:
        logger.exception("%s Error toggling phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to toggle phone number"}), 500


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>', methods=['DELETE'])
@require_permission("rca_phones", "write")
def remove_rca_phone(user_id, phone_id: int):
    """Remove a phone number."""
    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": "Could not resolve organization"}), 400

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM rca_notification_phones WHERE id = %s AND org_id = %s",
                    (phone_id, org_id),
                )
                if cursor.rowcount == 0:
                    return jsonify({"error": "Phone number not found"}), 404
                conn.commit()

        record_audit_event("", user_id, "remove_notification_phone", "rca_phone", str(phone_id), {}, request)
        return jsonify({"status": "success"})

    except Exception:
        logger.exception("%s Error removing phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to remove phone number"}), 500
