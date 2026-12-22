import logging
import re
import secrets
from datetime import timezone
from flask import Blueprint, jsonify, request
from psycopg2.extras import RealDictCursor
from routes.audit_routes import record_audit_event
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.db_adapters import connect_to_db_as_user
from utils.log_sanitizer import sanitize
from utils.web.limiter_ext import limiter
from utils.auth.service_tokens import token_digest, token_expiry

logger = logging.getLogger(__name__)
mcp_token_bp = Blueprint('mcp_token', __name__)
_LOG_PREFIX = "[MCPToken]"

ACCESS_FULL = "full"
ACCESS_READ_ONLY = "read_only"
_ACCESS_LEVELS = (ACCESS_FULL, ACCESS_READ_ONLY)
NOTE_MAX = 500


def _generate_token():
    return f"aurora_mcp_{secrets.token_urlsafe(48)}"


def _to_iso(dt):
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# Admins only: a token reaches Aurora from outside with its owner's role.
# Members keep listing and revoking tokens they already hold.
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
        try:
            expires_at = token_expiry(data.get('expires_days'))
        except ValueError:
            return jsonify({'error': 'expires_days must be a positive integer in a valid range'}), 400
        token = _generate_token()
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
                cursor.execute("""
                    INSERT INTO mcp_tokens (token, user_id, org_id, name, expires_at, status, access, note)
                    VALUES (%s, %s, %s, %s, %s, 'active', %s, %s)
                    RETURNING id, name, created_at, expires_at, access, note
                """, (token_digest(token), user_id, org_id, name, expires_at, access, note))
                result = cursor.fetchone()
                conn.commit()

        logger.info(f"Created MCP token for user {sanitize(user_id)}, name: {sanitize(name)}")
        record_audit_event(org_id, user_id, "create_mcp_token", "mcp_token", str(result['id']),
                           {"name": name, "access": access, "expires_at": _to_iso(expires_at)}, request)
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
                cursor.execute("""
                    SELECT t.id, t.name, t.created_at, t.last_used_at, t.expires_at,
                           CASE WHEN t.status = 'active' AND t.expires_at IS NOT NULL
                                     AND t.expires_at <= NOW() THEN 'expired'
                                ELSE t.status END AS status,
                           t.access, t.note,
                           CONCAT('SHA-256 ', SUBSTRING(t.token, 8, 12)) AS token_preview,
                           t.user_id AS owner_id, u.email AS owner_email,
                           u.name AS owner_name, u.role AS owner_role
                    FROM mcp_tokens t
                    LEFT JOIN users u ON u.id = t.user_id AND u.org_id = t.org_id
                    WHERE t.org_id = %s AND (%s OR t.user_id = %s)
                    ORDER BY t.created_at DESC
                """, (org_id, org_wide, user_id))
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


@mcp_token_bp.route('/api/mcp/tokens/<int:token_id>', methods=['DELETE'])
@require_permission("connectors", "write")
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


_PERIOD_DAYS = {'7d': 7, '30d': 30, '90d': 90}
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
    days = _PERIOD_DAYS.get(request.args.get('period', '30d'))
    if days is None:
        return jsonify({'error': 'period must be 7d, 30d or 90d'}), 400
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
            cursor.execute("""
                WITH used AS (
                    SELECT token_id, COUNT(*) AS calls,
                           COUNT(*) FILTER (WHERE outcome = 'error') AS errors,
                           COUNT(*) FILTER (WHERE outcome = 'refused') AS refused,
                           MAX(called_at) AS last_call_at
                    FROM mcp_token_calls
                    WHERE org_id = %s AND called_at >= NOW() - make_interval(days => %s)
                    GROUP BY token_id
                )
                SELECT t.id, t.name, t.note, t.access, t.created_at, t.expires_at,
                       CASE WHEN t.status = 'active' AND t.expires_at IS NOT NULL
                                 AND t.expires_at <= NOW() THEN 'expired'
                            ELSE t.status END AS status,
                       u.email AS owner_email, u.name AS owner_name, u.role AS owner_role,
                       COALESCE(used.calls, 0) AS calls, COALESCE(used.errors, 0) AS errors,
                       COALESCE(used.refused, 0) AS refused, used.last_call_at
                FROM mcp_tokens t
                LEFT JOIN users u ON u.id = t.user_id AND u.org_id = t.org_id
                LEFT JOIN used ON used.token_id = t.id
                WHERE t.org_id = %s
                  AND (used.token_id IS NOT NULL
                       OR (t.status = 'active' AND (t.expires_at IS NULL OR t.expires_at > NOW())))
                ORDER BY COALESCE(used.calls, 0) DESC, t.created_at DESC
            """, (org_id, days, org_id))
            tokens = cursor.fetchall()

            cursor.execute("""
                SELECT c.id, c.token_id, t.name AS token_name,
                       c.tool, c.outcome, c.duration_ms, c.called_at
                FROM mcp_token_calls c
                JOIN mcp_tokens t ON t.id = c.token_id
                WHERE c.org_id = %s AND c.called_at >= NOW() - make_interval(days => %s)
                  AND (%s::int IS NULL OR c.token_id = %s::int)
                ORDER BY c.called_at DESC, c.id DESC
                LIMIT %s
            """, (org_id, days, token_filter, token_filter, _RECENT_CALLS))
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
