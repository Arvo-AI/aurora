import logging
import secrets
from datetime import timezone
from flask import Blueprint, jsonify, request
from psycopg2.extras import RealDictCursor
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import resolve_org_id, set_rls_context
from utils.db.db_adapters import connect_to_db_as_user
from utils.log_sanitizer import sanitize
from utils.web.limiter_ext import limiter
from utils.auth.service_tokens import token_digest, token_expiry

logger = logging.getLogger(__name__)
kubectl_token_bp = Blueprint('kubectl_token', __name__)

_ORG_CONTEXT_REQUIRED = 'Organization context required'

def generate_token():
    return f"aurora_kubectl_{secrets.token_urlsafe(48)}"

def _to_iso(dt):
    if not dt:
        return None
    # If datetime is naive (no timezone), assume it's UTC
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

@kubectl_token_bp.route('/api/kubectl/tokens', methods=['POST'])
@require_permission("connectors", "write")
@limiter.limit("5 per minute;20 per hour")
def create_token(user_id):
    try:
        data = request.get_json() or {}
        cluster_name = data.get('cluster_name', 'Unnamed Cluster')
        notes = data.get('notes', '')
        try:
            # 0 and an empty value have always meant a token with no end date here.
            expires_at = token_expiry(data.get('expires_days') or None)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        token = generate_token()
        org_id = resolve_org_id(user_id)
        if not org_id:
            return jsonify({'error': 'Organization context required to create kubectl tokens'}), 400
        conn = connect_to_db_as_user()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            set_rls_context(cursor, conn, user_id, log_prefix="[kubectl_token:create_token]")
            cursor.execute("""
                INSERT INTO kubectl_agent_tokens (token, user_id, org_id, cluster_name, notes, expires_at, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'active')
                RETURNING id, cluster_name, created_at, expires_at
            """, (token_digest(token), user_id, org_id, cluster_name, notes, expires_at))
            result = cursor.fetchone()
            conn.commit()
            cursor.close()
        finally:
            conn.close()
        logger.info(f"Created kubectl token for user {sanitize(user_id)}, cluster: {sanitize(cluster_name)}")
        return jsonify({
            'success': True,
            'token': token,
            'cluster_name': result['cluster_name'],
            'created_at': _to_iso(result['created_at']),
            'expires_at': _to_iso(result['expires_at']),
            'message': 'Token created successfully. Save this token - it will only be shown once!'
        }), 201
    except Exception as e:
        logger.error(f"Error creating kubectl token: {e}", exc_info=True)
        return jsonify({'error': 'Failed to create token'}), 500

@kubectl_token_bp.route('/api/kubectl/tokens', methods=['GET'])
@require_permission("connectors", "read")
@limiter.limit("30 per minute")
def list_tokens(user_id):
    try:
        conn = connect_to_db_as_user()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[kubectl_token:list_tokens]")
            if not org_id:
                return jsonify({'error': _ORG_CONTEXT_REQUIRED}), 400
            cursor.execute("""
                SELECT id, cluster_name, cluster_id, created_at, last_connected_at, expires_at,
                       CASE WHEN status = 'active' AND expires_at <= NOW() THEN 'expired' ELSE status END AS status, notes,
                       CONCAT('SHA-256 ', SUBSTRING(token, 8, 12)) as token_preview
                FROM kubectl_agent_tokens WHERE org_id = %s ORDER BY created_at DESC
            """, (org_id,))
            tokens = cursor.fetchall()
            cursor.close()
        finally:
            conn.close()
        for token in tokens:
            token['created_at'] = _to_iso(token['created_at'])
            token['last_connected_at'] = _to_iso(token['last_connected_at'])
            token['expires_at'] = _to_iso(token['expires_at'])
        return jsonify({'tokens': tokens}), 200
    except Exception as e:
        logger.error(f"Error listing kubectl tokens: {e}", exc_info=True)
        return jsonify({'error': 'Failed to list tokens'}), 500

@kubectl_token_bp.route('/api/kubectl/connections', methods=['GET'])
@require_permission("connectors", "read")
@limiter.limit("30 per minute")
def list_connections(user_id):
    try:
        token_filter = request.args.get('token')
        conn = connect_to_db_as_user()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[kubectl_token:list_connections]")
            if not org_id:
                return jsonify({'error': _ORG_CONTEXT_REQUIRED}), 400
            cursor.execute("UPDATE active_kubectl_connections SET status = 'stale' WHERE last_heartbeat < NOW() - INTERVAL '3 minutes'")
            cursor.execute("UPDATE active_kubectl_connections SET status = 'active' WHERE last_heartbeat >= NOW() - INTERVAL '3 minutes'")
            conn.commit()
            query = """SELECT c.cluster_id, c.connected_at, c.last_heartbeat, c.agent_version, c.status, t.cluster_name
                       FROM active_kubectl_connections c JOIN kubectl_agent_tokens t ON c.token = t.token
                       WHERE t.org_id = %s AND t.status = 'active' AND (t.expires_at IS NULL OR t.expires_at > NOW())""" + (" AND c.token = %s" if token_filter else "") + " ORDER BY c.connected_at DESC"
            cursor.execute(query, (org_id, token_digest(token_filter)) if token_filter else (org_id,))
            connections = cursor.fetchall()
            cursor.close()
        finally:
            conn.close()
        for conn_data in connections:
            conn_data['connected_at'] = _to_iso(conn_data['connected_at'])
            conn_data['last_heartbeat'] = _to_iso(conn_data['last_heartbeat'])
        return jsonify({'connections': connections}), 200
    except Exception as e:
        logger.error(f"Error listing kubectl connections: {e}", exc_info=True)
        return jsonify({'error': 'Failed to list connections'}), 500

@kubectl_token_bp.route('/api/kubectl/connections/<cluster_id>', methods=['DELETE'])
@require_permission("connectors", "write")
@limiter.limit("10 per minute;30 per hour")
def disconnect_cluster(user_id, cluster_id):
    try:
        conn = connect_to_db_as_user()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[kubectl_token:disconnect_cluster]")
            if not org_id:
                return jsonify({'error': _ORG_CONTEXT_REQUIRED}), 400
            cursor.execute("""
                SELECT c.token, t.cluster_name FROM active_kubectl_connections c
                JOIN kubectl_agent_tokens t ON c.token = t.token
                WHERE c.cluster_id = %s AND t.org_id = %s
            """, (cluster_id, org_id))
            
            result = cursor.fetchone()
            if not result:
                cursor.close()
                conn.close()
                return jsonify({'error': 'Cluster not found or unauthorized'}), 403
            
            token = result['token']
            cluster_name = result['cluster_name']
            
            # Revoke the token so it can't reconnect
            cursor.execute("UPDATE kubectl_agent_tokens SET status = 'revoked' WHERE token = %s", (token,))
            # Delete the active connection
            cursor.execute("DELETE FROM active_kubectl_connections WHERE cluster_id = %s", (cluster_id,))
            conn.commit()
            cursor.close()
        finally:
            conn.close()
        logger.info(f"Disconnected kubectl cluster {sanitize(cluster_id)} (revoked token) for user {sanitize(user_id)}")

        # Delete discovered infrastructure nodes from Memgraph for this cluster only
        try:
            from services.graph.memgraph_client import get_memgraph_client
            get_memgraph_client().delete_services_for_cluster(user_id, cluster_name)
        except Exception as e:
            logger.warning("Failed to delete Memgraph nodes for user=%s cluster=%s: %s", user_id, cluster_name, e)

        # Return command to delete agent from cluster (Helm deployment)
        delete_command = "helm uninstall aurora-kubectl-agent -n <your-namespace>"
        
        return jsonify({
            'cluster_name': cluster_name,
            'delete_command': delete_command,
            'message': 'Token revoked successfully'
        }), 200
    except Exception as e:
        logger.error(f"Error disconnecting kubectl cluster: {e}", exc_info=True)
        return jsonify({'error': 'Failed to disconnect cluster'}), 500
