import logging
import re
import secrets
from datetime import datetime, timezone
from functools import wraps
from flask import Blueprint, jsonify, request
from psycopg2.extras import RealDictCursor
from routes.audit_routes import record_audit_event
from utils.auth.enforcer import request_capped_to_viewer
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.db_adapters import connect_to_db_as_user
from utils.log_sanitizer import sanitize
from utils.web.limiter_ext import limiter
from utils.auth.service_tokens import MCP_TOKEN_STATE_SQL, token_digest, token_expiry

logger = logging.getLogger(__name__)
mcp_token_bp = Blueprint('mcp_token', __name__)
_LOG_PREFIX = "[MCPToken]"

ACCESS_FULL = "full"
ACCESS_READ_ONLY = "read_only"
_ACCESS_LEVELS = (ACCESS_FULL, ACCESS_READ_ONLY)
NOTE_MAX = 500
DEFAULT_LIFETIME_DAYS = 90  # what the page offers first


def _expiry(data):
    """When a token stops working, from expires_days or expires_at: (when, None) or (None, message).

    Neither sent: DEFAULT_LIFETIME_DAYS. expires_days sent as null: never.
    expires_at is a moment with a time zone, in the future.
    """
    if 'expires_days' in data and 'expires_at' in data:
        return None, 'Send expires_days or expires_at, not both'
    if 'expires_at' not in data:
        try:
            return token_expiry(data.get('expires_days', DEFAULT_LIFETIME_DAYS)), None
        except ValueError:
            return None, 'expires_days must be a positive integer in a valid range'
    try:
        when = datetime.fromisoformat(str(data['expires_at']))
    except ValueError:
        return None, 'expires_at must be a date and time, such as 2027-01-31T23:59:59Z'
    if when.tzinfo is None:
        return None, 'expires_at must include a time zone'
    if when <= datetime.now(timezone.utc):
        return None, 'expires_at must be in the future'
    return when, None


def _token_owner(cursor, admin_id, org_id, for_user_id):
    """Who a new token acts as, the admin or a member who is not an admin: (id, None) or (None, message).

    Another admin makes their own: a token acting as one admin but held by
    another would blur who did what with an admin's access.
    """
    if for_user_id in (None, '', admin_id):
        return admin_id, None
    if not isinstance(for_user_id, str):
        return None, 'for_user_id must be a member id'
    cursor.execute("SELECT role FROM users WHERE id = %s AND org_id = %s", (for_user_id, org_id))
    row = cursor.fetchone()
    if not row:
        return None, 'That person is not a member of this organization'
    if row['role'] == 'admin':
        return None, 'Another admin creates their own tokens'
    return for_user_id, None


def _generate_token():
    return f"aurora_mcp_{secrets.token_urlsafe(48)}"


def _to_iso(dt):
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# Admins only: a token reaches Aurora from outside with its owner's role. An
# admin makes one for themselves or for a member (for_user_id), and it then
# acts as that member. Members keep listing, revoking and rotating their own.
@mcp_token_bp.route('/api/mcp/tokens', methods=['POST'])
@require_permission("org", "manage")
@limiter.limit("5 per minute;20 per hour")
def create_mcp_token(user_id):
    try:
        data = request.get_json() or {}
        name = str(data.get('name') or 'Unnamed Token')[:100]
        access = data.get('access', ACCESS_FULL)
        note = data.get('note')
        note = note.strip() if isinstance(note, str) else ''
        if not note:
            return jsonify({'error': 'Say what this token is for'}), 400
        if len(note) > NOTE_MAX:
            return jsonify({'error': f'The note is longer than {NOTE_MAX} characters'}), 400
        if access not in _ACCESS_LEVELS:
            return jsonify({'error': "access must be 'full' or 'read_only'"}), 400
        expires_at, problem = _expiry(data)
        if problem:
            return jsonify({'error': problem}), 400
        token = _generate_token()
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
                owner_id, problem = _token_owner(cursor, user_id, org_id, data.get('for_user_id'))
                if problem:
                    return jsonify({'error': problem}), 400
                cursor.execute("""
                    INSERT INTO mcp_tokens (token, user_id, org_id, name, expires_at, status, access, note, issued_by)
                    VALUES (%s, %s, %s, %s, %s, 'active', %s, %s, %s)
                    RETURNING id, name, created_at, expires_at, access, note
                """, (token_digest(token), owner_id, org_id, name, expires_at, access, note,
                      user_id if owner_id != user_id else None))
                result = cursor.fetchone()
                conn.commit()

        logger.info(f"Created MCP token for user {sanitize(owner_id)} by {sanitize(user_id)}, name: {sanitize(name)}")
        # The audit entry's actor is the admin who made it; for_user_id is who it acts as.
        detail = {"name": name, "access": access, "expires_at": _to_iso(expires_at)}
        if owner_id != user_id:
            detail["for_user_id"] = owner_id
        record_audit_event(org_id, user_id, "create_mcp_token", "mcp_token", str(result['id']), detail, request)
        return jsonify({
            'success': True,
            'token': token,
            'id': result['id'],
            'name': result['name'],
            'access': result['access'],
            'note': result['note'],
            'created_at': _to_iso(result['created_at']),
            'expires_at': _to_iso(result['expires_at']),
            'message': 'Token created. Save this token - it will only be shown once!'
        }), 201
    except Exception as e:
        logger.error(f"Error creating MCP token: {e}", exc_info=True)
        return jsonify({'error': 'Failed to create token'}), 500


def _list_tokens(user_id, org_wide):
    try:
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
                cursor.execute(f"""
                    SELECT t.id, t.name, t.created_at, t.last_used_at, t.expires_at,
                           {MCP_TOKEN_STATE_SQL} AS status,
                           t.access, t.note,
                           CONCAT('SHA-256 ', SUBSTRING(t.token, 8, 12)) AS token_preview,
                           t.user_id AS owner_id, u.email AS owner_email,
                           u.name AS owner_name, u.role AS owner_role,
                           -- Set only while an admin holds the secret of a member's token.
                           t.issued_by IS NOT NULL AS issued,
                           COALESCE(t.issued_by = %s, false) AS issued_by_me,
                           COALESCE(c.name, c.email) AS issued_by
                    FROM mcp_tokens t
                    LEFT JOIN users u ON u.id = t.user_id AND u.org_id = t.org_id
                    LEFT JOIN users c ON c.id = t.issued_by AND c.org_id = t.org_id
                    WHERE t.org_id = %s AND (%s OR t.user_id = %s)
                    ORDER BY t.created_at DESC
                """, (user_id, org_id, org_wide, user_id))
                tokens = cursor.fetchall()

        for t in tokens:
            t['created_at'] = _to_iso(t['created_at'])
            t['last_used_at'] = _to_iso(t['last_used_at'])
            t['expires_at'] = _to_iso(t['expires_at'])
            t['is_mine'] = t['owner_id'] == user_id

        return jsonify({'tokens': tokens}), 200
    except Exception as e:
        logger.error(f"Error listing MCP tokens: {e}", exc_info=True)
        return jsonify({'error': 'Failed to list tokens'}), 500


def _revoke_token(user_id, token_id, any_owner):
    try:
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
                cursor.execute(
                    "UPDATE mcp_tokens SET status = 'revoked' "
                    "WHERE id = %s AND org_id = %s AND (%s OR user_id = %s) "
                    "RETURNING id, user_id, name",
                    (token_id, org_id, any_owner, user_id)
                )
                result = cursor.fetchone()
                conn.commit()

        if not result:
            return jsonify({'error': 'Token not found or unauthorized'}), 404

        logger.info(f"Revoked MCP token {token_id} for user {sanitize(user_id)}")
        record_audit_event(org_id, user_id, "revoke_mcp_token", "mcp_token", str(token_id),
                           {"name": result['name'], "owner_user_id": result['user_id']}, request)
        return jsonify({'success': True, 'message': 'Token revoked'}), 200
    except Exception as e:
        logger.error(f"Error revoking MCP token: {e}", exc_info=True)
        return jsonify({'error': 'Failed to revoke token'}), 500


# Only an admin's own tokens and those of members who are not admins: the
# secret goes to whoever rotates it, and one admin does not hold another's.
_MAY_ROTATE_SQL = """(t.user_id = %s OR (%s AND NOT EXISTS (
    SELECT 1 FROM users o WHERE o.id = t.user_id AND o.org_id = t.org_id AND o.role = 'admin')))"""


def _rotate_token(user_id, token_id, any_owner):
    """A new secret for a token that has not expired or been revoked.

    Name, note, owner, access and expiry stay as they were: rotating does not
    extend a token. The old secret stops working at once. The new one is shown
    to whoever rotated it, so issued_by becomes them, or nobody when the owner
    rotates their own; that also ends a pause (see MCP_TOKEN_STATE_SQL).
    """
    try:
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400
        token = _generate_token()
        with connect_to_db_as_user() as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
            cursor.execute(f"""
                UPDATE mcp_tokens t
                SET token = %s, issued_by = CASE WHEN t.user_id = %s THEN NULL ELSE %s END
                WHERE t.id = %s AND t.org_id = %s
                  AND ({MCP_TOKEN_STATE_SQL}) IN ('active', 'paused')
                  AND {_MAY_ROTATE_SQL}
                RETURNING t.id, t.name, t.user_id, t.expires_at
            """, (token_digest(token), user_id, user_id, token_id, org_id, user_id, any_owner))
            result = cursor.fetchone()
            conn.commit()

        if not result:
            return jsonify({'error': 'No working token you can rotate has this id'}), 404

        logger.info(f"Rotated MCP token {token_id} by {sanitize(user_id)}")
        record_audit_event(org_id, user_id, "rotate_mcp_token", "mcp_token", str(token_id),
                           {"name": result['name'], "owner_user_id": result['user_id']}, request)
        return jsonify({
            'success': True,
            'token': token,
            'id': result['id'],
            'name': result['name'],
            'expires_at': _to_iso(result['expires_at']),
        }), 200
    except Exception:
        logger.exception("Error rotating MCP token")
        return jsonify({'error': 'Failed to rotate token'}), 500


@mcp_token_bp.route('/api/mcp/tokens', methods=['GET'])
@require_permission("connectors", "read")
@limiter.limit("30 per minute")
def list_mcp_tokens(user_id):
    """The caller's own tokens."""
    return _list_tokens(user_id, org_wide=False)


# Every token in the org with its owner. Admins only: a token acts as its
# owner, so the list shows who can reach Aurora from outside and with which role.
@mcp_token_bp.route('/api/mcp/tokens/org', methods=['GET'])
@require_permission("org", "manage")
@limiter.limit("30 per minute")
def list_org_mcp_tokens(user_id):
    return _list_tokens(user_id, org_wide=True)


def _not_by_a_read_only_token(view):
    """Refuse a call made with a read-only MCP token.

    Owners revoke and rotate their own tokens with read access, so a Viewer an
    admin made a token for can still turn it off or replace a lost secret. A
    read-only token holds a Viewer's rights too, but must not rotate its owner's
    full-access token: the new secret would give it their whole role.
    """
    @wraps(view)
    def wrapper(*args, **kwargs):
        if request_capped_to_viewer():
            return jsonify({'error': 'A read-only token cannot change tokens'}), 403
        return view(*args, **kwargs)
    return wrapper


@mcp_token_bp.route('/api/mcp/tokens/<int:token_id>', methods=['DELETE'])
@require_permission("connectors", "read")
@_not_by_a_read_only_token
@limiter.limit("10 per minute;30 per hour")
def revoke_mcp_token(user_id, token_id):
    """Owners revoke their own tokens."""
    return _revoke_token(user_id, token_id, any_owner=False)


@mcp_token_bp.route('/api/mcp/tokens/org/<int:token_id>', methods=['DELETE'])
@require_permission("org", "manage")
@limiter.limit("10 per minute;30 per hour")
def revoke_org_mcp_token(user_id, token_id):
    """Admins revoke any token in their org."""
    return _revoke_token(user_id, token_id, any_owner=True)


@mcp_token_bp.route('/api/mcp/tokens/<int:token_id>/rotate', methods=['POST'])
@require_permission("connectors", "read")
@_not_by_a_read_only_token
@limiter.limit("5 per minute;20 per hour")
def rotate_mcp_token(user_id, token_id):
    """Owners rotate their own tokens."""
    return _rotate_token(user_id, token_id, any_owner=False)


@mcp_token_bp.route('/api/mcp/tokens/org/<int:token_id>/rotate', methods=['POST'])
@require_permission("org", "manage")
@limiter.limit("5 per minute;20 per hour")
def rotate_org_mcp_token(user_id, token_id):
    """Admins rotate members' tokens, and their own."""
    return _rotate_token(user_id, token_id, any_owner=True)


# Admins only, like making a token. An expired token can be given a new date
# and then works again with the same secret; a revoked one cannot.
@mcp_token_bp.route('/api/mcp/tokens/org/<int:token_id>', methods=['PATCH'])
@require_permission("org", "manage")
@limiter.limit("10 per minute;30 per hour")
def change_mcp_token_expiry(user_id, token_id):
    try:
        data = request.get_json(silent=True) or {}
        if 'expires_days' not in data and 'expires_at' not in data:
            return jsonify({'error': 'Send expires_days or expires_at'}), 400
        expires_at, problem = _expiry(data)
        if problem:
            return jsonify({'error': problem}), 400
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
            cursor.execute("""
                UPDATE mcp_tokens t SET expires_at = %s
                FROM (SELECT id, expires_at FROM mcp_tokens WHERE id = %s FOR UPDATE) old
                WHERE t.id = old.id AND t.org_id = %s AND t.status = 'active'
                RETURNING t.id, t.name, t.user_id, old.expires_at AS old_expires_at, t.expires_at
            """, (expires_at, token_id, org_id))
            result = cursor.fetchone()
            conn.commit()

        if not result:
            return jsonify({'error': 'No token that is not revoked has this id'}), 404

        logger.info(f"Changed expiry of MCP token {token_id} by {sanitize(user_id)}")
        record_audit_event(org_id, user_id, "change_mcp_token_expiry", "mcp_token", str(token_id), {
            "name": result['name'], "owner_user_id": result['user_id'],
            "old_expires_at": _to_iso(result['old_expires_at']),
            "new_expires_at": _to_iso(result['expires_at']),
        }, request)
        return jsonify({'success': True, 'id': result['id'], 'expires_at': _to_iso(result['expires_at'])}), 200
    except Exception:
        logger.exception("Error changing MCP token expiry")
        return jsonify({'error': 'Failed to change expiry'}), 500


# None: all time. Calls are kept as access history and never pruned.
_PERIOD_DAYS = {'7d': 7, '30d': 30, '90d': 90, '1y': 365, 'all': None}
_OUTCOMES = ('ok', 'error', 'refused', 'limited')
_RECENT_CALLS = 100
_TOKEN_ID = re.compile(r"\d{1,10}", re.ASCII)
_INT_MAX = 2**31 - 1  # mcp_tokens.id is a SERIAL (INTEGER)


# What each token did over a period (aurora_mcp/activity.py records the calls).
# Admins only, like the org-wide token list: it shows who reaches Aurora from
# outside and what they ran.
@mcp_token_bp.route('/api/mcp/tokens/activity', methods=['GET'])
@require_permission("org", "manage")
@limiter.limit("30 per minute")
def mcp_token_activity(user_id):
    period = request.args.get('period', '30d')
    if period not in _PERIOD_DAYS:
        return jsonify({'error': 'period must be 7d, 30d, 90d, 1y or all'}), 400
    days = _PERIOD_DAYS[period]
    outcome = request.args.get('outcome') or None
    if outcome is not None and outcome not in _OUTCOMES:
        return jsonify({'error': 'outcome must be ok, error, refused or limited'}), 400
    token_filter = request.args.get('token_id')
    if token_filter is not None and not (_TOKEN_ID.fullmatch(token_filter) and int(token_filter) <= _INT_MAX):
        return jsonify({'error': 'token_id must be a token id'}), 400
    token_filter = int(token_filter) if token_filter else None
    try:
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
            # Active tokens, and any other token that was used in the period.
            cursor.execute(f"""
                WITH used AS (
                    -- A limited row stands for a minute of calls turned away, not a call.
                    SELECT token_id, COUNT(*) FILTER (WHERE outcome <> 'limited') AS calls,
                           COUNT(*) FILTER (WHERE outcome = 'error') AS errors,
                           COUNT(*) FILTER (WHERE outcome = 'refused') AS refused,
                           COUNT(*) FILTER (WHERE outcome = 'limited') AS limited,
                           MAX(called_at) FILTER (WHERE outcome <> 'limited') AS last_call_at
                    FROM mcp_token_calls
                    WHERE org_id = %s
                      AND (%s::int IS NULL OR called_at >= NOW() - make_interval(days => %s::int))
                    GROUP BY token_id
                )
                SELECT t.id, t.name, t.note, t.access, t.created_at, t.expires_at,
                       {MCP_TOKEN_STATE_SQL} AS status,
                       u.email AS owner_email, u.name AS owner_name, u.role AS owner_role,
                       COALESCE(used.calls, 0) AS calls, COALESCE(used.errors, 0) AS errors,
                       COALESCE(used.refused, 0) AS refused, COALESCE(used.limited, 0) AS limited,
                       used.last_call_at
                FROM mcp_tokens t
                LEFT JOIN users u ON u.id = t.user_id AND u.org_id = t.org_id
                LEFT JOIN used ON used.token_id = t.id
                WHERE t.org_id = %s
                  AND (used.token_id IS NOT NULL OR ({MCP_TOKEN_STATE_SQL}) IN ('active', 'paused'))
                ORDER BY COALESCE(used.calls, 0) DESC, t.created_at DESC
            """, (org_id, days, days, org_id))
            tokens = cursor.fetchall()

            cursor.execute("""
                SELECT c.id, c.token_id, t.name AS token_name,
                       c.tool, c.outcome, c.duration_ms, c.called_at
                FROM mcp_token_calls c
                -- LEFT: a token that moved to another org with its owner is not
                -- visible here, but the calls it made in this org still are.
                LEFT JOIN mcp_tokens t ON t.id = c.token_id
                WHERE c.org_id = %s
                  AND (%s::int IS NULL OR c.called_at >= NOW() - make_interval(days => %s::int))
                  AND (%s::int IS NULL OR c.token_id = %s::int)
                  AND (%s::text IS NULL OR c.outcome = %s::text)
                ORDER BY c.called_at DESC, c.id DESC
                LIMIT %s
            """, (org_id, days, days, token_filter, token_filter, outcome, outcome, _RECENT_CALLS))
            calls = cursor.fetchall()

        for t in tokens:
            for key in ('created_at', 'expires_at', 'last_call_at'):
                t[key] = _to_iso(t[key])
        for c in calls:
            c['called_at'] = _to_iso(c['called_at'])
        return jsonify({'tokens': tokens, 'calls': calls, 'recent_limit': _RECENT_CALLS}), 200
    except Exception:
        logger.exception("Error reading MCP token activity")
        return jsonify({'error': 'Failed to load token activity'}), 500
