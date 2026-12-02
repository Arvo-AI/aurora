"""Phone numbers that get incident texts and may text Aurora questions.

A number belongs to one Aurora user, like a contact method on a profile. Anyone
in the organization, whatever their role, adds and confirms their own under
Settings, Account. It is confirmed by texting a code to Aurora's number from
that phone: the person texts first, so Aurora never messages a number nobody
proved is theirs. The inbound side is in text_inbound.py.

An admin sees every number in the organization, can switch one off or remove
it, and can put a number on another member's account. That member, and nobody
else, is then shown its code: a question texted from the number runs with the
member's access, so only they can hand it out.

rca_notification_phones is not row-level-security protected (see db_utils), so
every query in text_recipients filters on org_id.
"""
import logging
import secrets
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from routes.audit_routes import record_audit_event
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request
from utils.notifications import text_recipients as store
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
MAX_PHONES_PER_USER = 5
MAX_PHONES_PER_ORG = 50
_NO_ORG = "Could not resolve organization"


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
    """Whether this person may see and remove other members' numbers, and assign one."""
    from utils.auth.enforcer import enforce_with_reload
    return enforce_with_reload(user_id, org_id, "rca_phones", "manage")


def _confirm_step(phone: str, code: str) -> dict:
    """What Settings shows the owner so they can confirm the number is theirs."""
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


def _display_name(name, email) -> str:
    return name or email or "A member"


@rca_phones_bp.route('/api/rca-phones', methods=['GET'])
@require_permission("rca_phones", "read")
def list_rca_phones(user_id):
    """The caller's own numbers; for an admin, every member's.

    A pending code is shown only to the number's owner.
    """
    try:
        org_id = _get_org_id(user_id)
        if not org_id:
            return jsonify({"error": _NO_ORG}), 400
        manager = _can_manage(user_id, org_id)

        now = datetime.now()
        phones = []
        for row in store.list_numbers(org_id, user_id, everyone=manager):
            mine = row["owner_id"] == user_id
            pending = not row["is_verified"] and row["code"] and row["code_expires_at"] and row["code_expires_at"] > now
            added_by_other = row["added_by"] and row["added_by"] != row["owner_id"]
            phones.append({
                "id": row["id"],
                "phone": row["phone"],
                "is_verified": row["is_verified"],
                "is_enabled": row["is_enabled"],
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "verified_at": row["verified_at"].isoformat() if row["verified_at"] else None,
                "is_mine": mine,
                "owner_id": row["owner_id"],
                "owner_name": _display_name(row["owner_name"], row["owner_email"]),
                "added_by_name": row["added_by_name"] if added_by_other else None,
                "confirm_code": row["code"] if (mine and pending) else None,
            })
        return jsonify({
            "phones": phones,
            "configured": is_text_configured(),
            "aurora_number": aurora_number(),
            "can_manage": manager,
            # The caller's own timezone, for the quiet hours of Dynamic alerting texts.
            "timezone": store.timezone_of(user_id, org_id),
            # The people a number can be put on, for the admin's drop-down.
            "members": [
                {"id": m["id"], "name": _display_name(m["name"], m["email"])}
                for m in store.org_members(org_id)
            ] if manager else [],
        })

    except Exception:
        logger.exception("%s Error listing phone numbers", _LOG_PREFIX)
        return jsonify({"error": "Failed to retrieve phone numbers"}), 500


@rca_phones_bp.route('/api/rca-phones/add', methods=['POST'])
@require_permission("rca_phones", "write")
def add_rca_phone(user_id):
    """Add a phone number to the caller's account, or, as an admin, to a member's.

    It stays pending until its code is texted in from that phone.
    """
    data = request.get_json(silent=True) or {}
    phone = normalize_phone(data.get('phone'))
    if not phone:
        return jsonify({"error": "Enter a phone number with its country code, like +14155550123"}), 400
    owner_id = data.get('owner_user_id') or user_id
    if not isinstance(owner_id, str):
        return jsonify({"error": "owner_user_id must be a user id"}), 400
    for_self = owner_id == user_id
    # Agreeing to get texts is the owner's to give. For someone else's number
    # it is given when they text the code from that phone.
    if for_self and data.get('consent') is not True:
        return jsonify({"error": "Agree to receive texts at this number before adding it"}), 400
    if not is_text_configured():
        return _not_set_up()

    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": _NO_ORG}), 400

    try:
        owner_name = None
        if not for_self:
            if not _can_manage(user_id, org_id):
                return jsonify({"error": "Only an admin can add a number for someone else"}), 403
            owner = next((m for m in store.org_members(org_id) if m["id"] == owner_id), None)
            if owner is None:
                return jsonify({"error": "That person is not a member of this organization"}), 400
            owner_name = _display_name(owner["name"], owner["email"])

        code = _generate_code()
        expires_at = datetime.now() + timedelta(minutes=CODE_EXPIRATION_MINUTES)
        outcome = store.add_number(
            org_id, owner_id, user_id, phone, code, expires_at,
            consented=for_self, user_limit=MAX_PHONES_PER_USER, org_limit=MAX_PHONES_PER_ORG,
        )
        if outcome == store.ALREADY_CONFIRMED:
            return jsonify({"error": "This number is already added and confirmed"}), 400
        if outcome == store.USER_LIMIT:
            return jsonify({"error": "This account has reached its limit of phone numbers"}), 400
        if outcome == store.ORG_LIMIT:
            return jsonify({"error": "This organization has reached its limit of phone numbers"}), 400

        # The owner's clock starts as that of whoever added the number (their
        # browser's timezone). One the owner already chose is left alone.
        browser_timezone = store.valid_timezone(data.get('timezone'))
        if browser_timezone:
            try:
                store.set_timezone(owner_id, org_id, browser_timezone, only_if_unset=True)
            except Exception:
                # The number is added either way; the timezone can be set under Settings, Account.
                logger.exception("%s Could not save a timezone with a new number", _LOG_PREFIX)

        logger.info("%s Phone number added, waiting for its code", _LOG_PREFIX)
        record_audit_event(org_id, user_id, "add_notification_phone", "rca_phone", mask_phone(phone),
                           {"owner_user_id": owner_id}, request)
        if for_self:
            return jsonify(_confirm_step(phone, code))
        # The code is the owner's to see, on their own Account page.
        return jsonify({
            "status": "success", "phone": phone, "code": None, "owner_name": owner_name,
            "aurora_number": aurora_number(), "expires_in_minutes": CODE_EXPIRATION_MINUTES,
            "instruction": "%s confirms it under Settings, Account." % owner_name,
        })

    except Exception:
        logger.exception("%s Error adding phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to add phone number"}), 500


@rca_phones_bp.route('/api/rca-phones/timezone', methods=['POST'])
@require_permission("rca_phones", "write")
def set_my_timezone(user_id):
    """Set the caller's own timezone, like America/Los_Angeles.

    A Dynamic alerting text reaches a person only on a weekday daytime of
    this timezone.
    """
    data = request.get_json(silent=True) or {}
    name = store.valid_timezone(data.get('timezone'))
    if not name:
        return jsonify({"error": "Choose a timezone from the list"}), 400
    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": _NO_ORG}), 400
    try:
        if not store.set_timezone(user_id, org_id, name):
            return jsonify({"error": "Failed to save the timezone"}), 500
        return jsonify({"status": "success", "timezone": name})
    except Exception:
        logger.exception("%s Error saving a timezone", _LOG_PREFIX)
        return jsonify({"error": "Failed to save the timezone"}), 500


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>/code', methods=['POST'])
@require_permission("rca_phones", "write")
def new_code(user_id, phone_id: int):
    """A fresh code for one of the caller's own numbers that is still waiting."""
    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": _NO_ORG}), 400
    if not is_text_configured():
        return _not_set_up()

    try:
        code = _generate_code()
        expires_at = datetime.now() + timedelta(minutes=CODE_EXPIRATION_MINUTES)
        phone = store.new_code(phone_id, org_id, user_id, code, expires_at)
        if not phone:
            return jsonify({"error": "Phone number not found or already confirmed"}), 404
        return jsonify(_confirm_step(phone, code))

    except Exception:
        logger.exception("%s Error making a new code", _LOG_PREFIX)
        return jsonify({"error": "Failed to make a new code"}), 500


def _owner_scope(user_id: str, org_id: str) -> str | None:
    """None when the caller may act on any member's number, else their own id."""
    return None if _can_manage(user_id, org_id) else user_id


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>/toggle', methods=['POST'])
@require_permission("rca_phones", "write")
def toggle_rca_phone(user_id, phone_id: int):
    """Turn texts to a confirmed number on or off: your own, or as an admin anyone's."""
    data = request.get_json(silent=True) or {}
    is_enabled = data.get('is_enabled')
    if not isinstance(is_enabled, bool):
        return jsonify({"error": "is_enabled field is required"}), 400

    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": _NO_ORG}), 400

    try:
        if not store.switch(phone_id, org_id, is_enabled, owner_id=_owner_scope(user_id, org_id)):
            return jsonify({"error": "Phone number not found or not confirmed"}), 404
        record_audit_event(org_id, user_id, "toggle_notification_phone", "rca_phone", str(phone_id),
                           {"is_enabled": is_enabled}, request)
        return jsonify({"status": "success"})

    except Exception:
        logger.exception("%s Error toggling phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to toggle phone number"}), 500


@rca_phones_bp.route('/api/rca-phones/<int:phone_id>', methods=['DELETE'])
@require_permission("rca_phones", "write")
def remove_rca_phone(user_id, phone_id: int):
    """Remove a phone number: your own, or as an admin anyone's."""
    org_id = _get_org_id(user_id)
    if not org_id:
        return jsonify({"error": _NO_ORG}), 400

    try:
        if not store.remove(phone_id, org_id, owner_id=_owner_scope(user_id, org_id)):
            return jsonify({"error": "Phone number not found"}), 404
        record_audit_event(org_id, user_id, "remove_notification_phone", "rca_phone", str(phone_id), {}, request)
        return jsonify({"status": "success"})

    except Exception:
        logger.exception("%s Error removing phone number", _LOG_PREFIX)
        return jsonify({"error": "Failed to remove phone number"}), 500
