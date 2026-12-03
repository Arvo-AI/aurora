import logging
import secrets
from datetime import datetime, timedelta, timezone
from flask import Blueprint, jsonify, request
from psycopg2.extras import RealDictCursor
from routes.audit_routes import record_audit_event
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.db_adapters import connect_to_db_as_user
from utils.log_sanitizer import sanitize
from utils.web.limiter_ext import limiter

logger = logging.getLogger(__name__)
mcp_token_bp = Blueprint('mcp_token', __name__)
_LOG_PREFIX = "[MCPToken]"

ACCESS_FULL = "full"
ACCESS_READ_ONLY = "read_only"
_ACCESS_LEVELS = (ACCESS_FULL, ACCESS_READ_ONLY)


def _generate_token():
    # Tokens are stored in plaintext (consistent with kubectl_agent_tokens).
    # Future hardening: store SHA-256 hash, compare hashes on lookup.
    return f"aurora_mcp_{secrets.token_urlsafe(48)}"


def _to_iso(dt):
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


@mcp_token_bp.route('/api/mcp/tokens', methods=['POST'])
@require_permission("connectors", "write")
@limiter.limit("5 per minute;20 per hour")
def create_mcp_token(user_id):
    try:
        data = request.get_json() or {}
        name = str(data.get('name') or 'Unnamed Token')[:100]
        access = data.get('access', ACCESS_FULL)
        if access not in _ACCESS_LEVELS:
            return jsonify({'error': "access must be 'full' or 'read_only'"}), 400
        expires_days = data.get('expires_days')
        token = _generate_token()
        if expires_days is not None:
            try:
                expires_days = int(expires_days)
            except (ValueError, TypeError):
                return jsonify({'error': 'expires_days must be a positive integer'}), 400
            if expires_days < 1:
                return jsonify({'error': 'expires_days must be a positive integer'}), 400
            expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days)
        else:
            expires_at = None
        org_id = get_org_id_from_request()
        if not org_id:
            return jsonify({'error': 'Organization context required'}), 400

        with connect_to_db_as_user() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
                cursor.execute("""
                    INSERT INTO mcp_tokens (token, user_id, org_id, name, expires_at, status, access)
                    VALUES (%s, %s, %s, %s, %s, 'active', %s)
                    RETURNING id, token, name, created_at, expires_at, access
                """, (token, user_id, org_id, name, expires_at, access))
                result = cursor.fetchone()
                conn.commit()

        logger.info(f"Created MCP token for user {sanitize(user_id)}, name: {sanitize(name)}")
        record_audit_event(org_id, user_id, "create_mcp_token", "mcp_token", str(result['id']),
                           {"name": name, "access": access, "expires_at": _to_iso(expires_at)}, request)
        return jsonify({
            'success': True,
            'token': result['token'],
            'id': result['id'],
            'name': result['name'],
            'access': result['access'],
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
                           t.access,
                           CONCAT(SUBSTRING(t.token, 1, 20), '...') AS token_preview,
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
