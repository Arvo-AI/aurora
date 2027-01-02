import logging
import json
import re
import secrets
import uuid
from flask import Blueprint, request, jsonify, session
from datetime import datetime
from utils.db.db_utils import connect_to_db_as_user
from utils.web.cors_utils import create_cors_response
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.web.limiter_ext import limiter
from utils.text.text_utils import TITLE_MAX_LENGTH as _TITLE_COLUMN_WIDTH, fit_title
from utils.db.connection_pool import db_pool
from routes.audit_routes import record_audit_event
from utils.auth.viewer_run import (
    CHAT_ACCESS_DENIED, CHAT_SCOPE_SQL, may_audit_chats, may_read_chat, new_chat_share_token,
    org_allows_public_links,
)


# Configure logging
logging.basicConfig(level=logging.INFO)

chat_bp = Blueprint('chat', __name__)
_LOG_PREFIX = "[ChatRoutes]"

# Maximum length for chat session titles (in characters)
TITLE_MAX_LENGTH = 50

CHAT_NOT_FOUND = "Chat not found"


def _read_refusal(user_id, org_id, row, scope_at):
    """The response refusing a chat read, or None when the caller may read it.

    ``row[scope_at:scope_at + 3]`` is the chat's owner then ``CHAT_SCOPE_SQL``'s
    two flags. A missing chat is 404; one the caller may not read
    (``may_read_chat``) is 403, with a message the chat page shows as is.
    """
    if not row:
        return jsonify({'error': CHAT_NOT_FOUND}), 404
    if not may_read_chat(user_id, org_id, *row[scope_at:scope_at + 3]):
        return jsonify({'error': CHAT_ACCESS_DENIED, 'code': 'chat_access_denied'}), 403
    return None

def generate_chat_title(messages):
    """Generate a chat title from the first few words of the first user message."""
    if not messages or len(messages) == 0:
        return "New Chat"
    
    # Find the first user message
    first_user_message = None
    for message in messages:
        if message.get('sender') == 'user':
            first_user_message = message.get('text', '')
            break
    
    if not first_user_message:
        return "New Chat"
    
    # Take first TITLE_MAX_LENGTH characters and trim to last complete word
    title = first_user_message[:TITLE_MAX_LENGTH]
    if len(first_user_message) > TITLE_MAX_LENGTH:
        last_space = title.rfind(' ')
        if last_space > 0:
            title = title[:last_space]
        title += "..."
    
    return title

@chat_bp.route('/sessions', methods=['GET'])
# Heaviest read in the app. The chat page mounts this list three times and each
# polls every 3s while a session is in_progress, so 60/min 429s one tab.
@limiter.limit("240 per minute")
@require_permission("chat", "read")
def get_chat_sessions(user_id):
    """Get all chat sessions visible to the user.
    
    Returns the user's own sessions. Pass ?scope=org to include
    all sessions in the org, for people who may audit chats
    (``may_audit_chats``); anyone else gets their own sessions.
    """

    org_id = get_org_id_from_request()
    scope = request.args.get('scope', 'user')
    if scope == 'org' and not may_audit_chats(user_id, org_id):
        scope = 'user'

    try:
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        
        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
        
        if scope == 'org':
            cursor.execute("""
                SELECT cs.id, cs.title, cs.created_at, cs.updated_at, 
                       CASE WHEN jsonb_typeof(cs.messages) = 'array'
                            THEN jsonb_array_length(cs.messages) ELSE 0 END as message_count,
                       CASE WHEN cs.ui_state IS NULL THEN '{}'::jsonb ELSE cs.ui_state END as ui_state,
                       COALESCE(cs.status, 'active') as status,
                       cs.user_id,
                       CASE WHEN cs.started_by_aurora THEN 'Aurora' ELSE u.name END as user_name
                FROM chat_sessions cs
                LEFT JOIN users u ON cs.user_id = u.id
                WHERE cs.org_id = %s AND cs.is_active = true
                  AND COALESCE(cs.ui_state->'triggerMetadata'->>'source', '') NOT IN ('prediscovery', 'auto_monitors')
                ORDER BY cs.updated_at DESC
            """, (org_id,))
        else:
            cursor.execute("""
                SELECT cs.id, cs.title, cs.created_at, cs.updated_at, 
                       CASE WHEN jsonb_typeof(cs.messages) = 'array'
                            THEN jsonb_array_length(cs.messages) ELSE 0 END as message_count,
                       CASE WHEN cs.ui_state IS NULL THEN '{}'::jsonb ELSE cs.ui_state END as ui_state,
                       COALESCE(cs.status, 'active') as status,
                       cs.user_id,
                       NULL as user_name
                FROM chat_sessions cs
                WHERE cs.org_id = %s AND cs.user_id = %s AND cs.is_active = true
                  AND COALESCE(cs.ui_state->'triggerMetadata'->>'source', '') NOT IN ('prediscovery', 'auto_monitors')
                ORDER BY cs.updated_at DESC
            """, (org_id, user_id))
        
        sessions = cursor.fetchall()
        
        result = []
        for s in sessions:
            session_dict = {
                'id': s[0],
                'title': s[1],
                'created_at': s[2].isoformat() if s[2] else None,
                'updated_at': s[3].isoformat() if s[3] else None,
                'message_count': s[4] or 0,
                'ui_state': s[5] if s[5] else {},
                'status': s[6] if s[6] else 'active',
                'user_id': s[7],
                'is_own': s[7] == user_id,
            }
            if scope == 'org' and s[8]:
                session_dict['user_name'] = s[8]
            result.append(session_dict)
        
        return jsonify({'sessions': result}), 200
        
    except Exception as e:
        logging.error(f"Error fetching chat sessions: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch chat sessions'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

def _fit_user_title(title):
    """A title the user wrote, cut only when it is too long for its column.

    One that fits is stored exactly as written: its spacing is the user's, and
    whether a title is still the default is decided by comparing it as stored.
    """
    if isinstance(title, str) and len(title) > _TITLE_COLUMN_WIDTH:
        return fit_title(title)
    return title


@chat_bp.route('/sessions', methods=['POST'])
@require_permission("chat", "write")
def create_chat_session(user_id):
    """Create a new chat session."""
    try:
        data = request.get_json()
        title = data.get('title')
        messages = data.get('messages', [])
        ui_state = data.get('ui_state', {})
        
        org_id = get_org_id_from_request()
        from utils.auth.viewer_run import viewer_may_run
        if org_id and not viewer_may_run(user_id, org_id):
            return jsonify({"error": "Chat isn't enabled for viewers in this organization."}), 403

        # Generate title from messages if not provided
        if not title:
            title = generate_chat_title(messages)
        title = _fit_user_title(title)

        session_id = str(uuid.uuid4())
        now = datetime.now()

        conn = connect_to_db_as_user()
        cursor = conn.cursor()

        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)

        cursor.execute("""
            INSERT INTO chat_sessions (id, user_id, org_id, title, messages, ui_state, created_at, updated_at, share_token)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (session_id, user_id, org_id, title, json.dumps(messages), json.dumps(ui_state), now, now,
              new_chat_share_token(org_id, cursor)))

        conn.commit()

        response_data = {
            'id': session_id,
            'title': title,
            'messages': messages,
            'ui_state': ui_state,
            'created_at': now.isoformat(),
            'updated_at': now.isoformat(),
            'status': 'active'
        }
        
        # Close connection BEFORE returning response to ensure transaction is fully committed
        cursor.close()
        conn.close()
        
        return jsonify(response_data), 201
        
    except Exception as e:
        logging.error(f"Error creating chat session: {e}", exc_info=True)
        return jsonify({'error': 'Failed to create chat session'}), 500
    finally:
        # Cleanup connections if they weren't closed in the success path
        if 'cursor' in locals() and cursor and not cursor.closed:
            cursor.close()
        if 'conn' in locals() and conn and not conn.closed:
            conn.close()

@chat_bp.route('/sessions/<session_id>', methods=['GET'])
@limiter.exempt
@require_permission("chat", "read")
def get_chat_session(user_id, session_id):
    """Get a specific chat session: the caller's own, or one ``may_read_chat`` allows."""
    org_id = get_org_id_from_request()

    try:
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        
        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
        
        cursor.execute(f"""
            SELECT cs.id, cs.title, cs.messages, cs.created_at, cs.updated_at,
                   CASE WHEN cs.ui_state IS NULL THEN '{{}}'::jsonb ELSE cs.ui_state END as ui_state,
                   COALESCE(cs.status, 'active') as status,
                   cs.user_id,
                   cs.incident_id,
                   cs.pending_turn,
                   cs.user_id, {CHAT_SCOPE_SQL}
            FROM chat_sessions cs
            WHERE cs.id = %s AND cs.org_id = %s AND cs.is_active = true AND cs.status != 'cancelled'
        """, (session_id, org_id))

        session_data = cursor.fetchone()

        refusal = _read_refusal(user_id, org_id, session_data, scope_at=10)
        if refusal:
            return refusal
        
        # Parse messages and extract images from multimodal content
        raw_messages = session_data[2] if session_data[2] else []
        parsed_messages = []
        
        for msg in raw_messages:
            text_content = msg.get('text')
            
            # Check if text is a stringified list (old format from before the fix)
            if isinstance(text_content, str) and text_content.startswith('[{'):
                try:
                    import ast
                    # Parse the string representation back to a Python list
                    text_content = ast.literal_eval(text_content)
                except (ValueError, SyntaxError) as e:
                    logging.warning(f"Failed to parse stringified multimodal content: {e}")
                    # Keep as string if parsing fails
            
            # Handle multimodal content (list with text and image_url parts)
            if isinstance(text_content, list):
                text_parts = []
                images = []
                
                for part in text_content:
                    if isinstance(part, dict):
                        if part.get('type') == 'text':
                            text_parts.append(part.get('text', ''))
                        elif part.get('type') == 'image_url' and 'image_url' in part:
                            # Extract data URL and parse it
                            data_url = part['image_url'].get('url', '')
                            if data_url.startswith('data:'):
                                # Parse data URL: data:image/png;base64,<data>
                                try:
                                    parts = data_url.split(',', 1)
                                    if len(parts) == 2:
                                        header = parts[0]  # data:image/png;base64
                                        data = parts[1]    # base64 data
                                        
                                        # Extract MIME type
                                        mime_type = header.split(';')[0].replace('data:', '')
                                        
                                        images.append({
                                            'displayData': data_url,  # Full data URL for display
                                            'type': mime_type,
                                            'data': data,
                                            'name': f'image_{len(images)}.{mime_type.split("/")[-1]}'
                                        })
                                except Exception as e:
                                    logging.error(f"Error parsing image data URL: {e}")
                
                # Update message with parsed content
                msg['text'] = ' '.join(text_parts)
                if images:
                    msg['images'] = images
            
            parsed_messages.append(msg)
        
        result = {
            'id': session_data[0],
            'title': session_data[1],
            'messages': parsed_messages,
            'created_at': session_data[3].isoformat() if session_data[3] else None,
            'updated_at': session_data[4].isoformat() if session_data[4] else None,
            'ui_state': session_data[5] if session_data[5] else {},
            'status': session_data[6] if session_data[6] else 'active',
            'user_id': session_data[7],
            'is_own': session_data[7] == user_id,
            'incident_id': str(session_data[8]) if session_data[8] else None,
            'pending_turn': session_data[9] if session_data[9] else None,
        }
        
        return jsonify(result), 200
        
    except Exception as e:
        logging.error(f"Error fetching chat session: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch chat session'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

@chat_bp.route('/sessions/<session_id>/status', methods=['GET'])
@limiter.exempt
@require_permission("chat", "read")
def get_chat_session_status(user_id, session_id):
    """Lightweight endpoint returning only session status and message count."""
    org_id = get_org_id_from_request()

    try:
        conn = connect_to_db_as_user()
        cursor = conn.cursor()

        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)

        cursor.execute(f"""
            SELECT COALESCE(cs.status, 'active'),
                   COALESCE(jsonb_array_length(cs.messages), 0),
                   cs.user_id, {CHAT_SCOPE_SQL}
            FROM chat_sessions cs
            WHERE cs.id = %s AND cs.org_id = %s AND cs.is_active = true AND cs.status != 'cancelled'
        """, (session_id, org_id))

        row = cursor.fetchone()
        refusal = _read_refusal(user_id, org_id, row, scope_at=2)
        if refusal:
            return refusal

        return jsonify({'status': row[0], 'message_count': row[1]}), 200

    except Exception as e:
        logging.error(f"Error fetching session status: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch session status'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

@chat_bp.route('/sessions/<session_id>', methods=['PUT'])
@require_permission("chat", "write")
def update_chat_session(user_id, session_id):
    """Update a chat session."""
    org_id = get_org_id_from_request()

    try:
        data = request.get_json()
        title = data.get('title')
        messages = data.get('messages')
        ui_state = data.get('ui_state')
        
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        
        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
        
        # Check if session exists and is not cancelled
        cursor.execute("""
            SELECT id, status FROM chat_sessions 
            WHERE id = %s AND org_id = %s AND user_id = %s AND is_active = true
        """, (session_id, org_id, user_id))
        
        session_row = cursor.fetchone()
        if not session_row:
            return jsonify({'error': 'Chat session not found'}), 404
        
        # Prevent updates to cancelled or completed sessions
        session_status = session_row[1] if len(session_row) > 1 else 'active'
        if session_status in ('cancelled', 'completed'):
            return jsonify({'error': 'Cannot update a cancelled or completed session'}), 403
        
        # Prepare update fields
        update_fields = []
        update_values = []
        
        if title is not None:
            update_fields.append("title = %s")
            update_values.append(_fit_user_title(title))
        
        if messages is not None:
            update_fields.append("messages = %s")
            update_values.append(json.dumps(messages))
            
            # Only auto-generate title if updating messages and no title provided AND the session has no existing title or has default title
            if title is None:
                # First, check if the session has an existing custom title
                cursor.execute("""
                    SELECT title FROM chat_sessions 
                    WHERE id = %s AND org_id = %s AND user_id = %s AND is_active = true
                """, (session_id, org_id, user_id))
                
                existing_session = cursor.fetchone()
                existing_title = existing_session[0] if existing_session else None
                
                # Only auto-generate if there's no existing title or if the existing title is "New Chat" (default)
                if not existing_title or existing_title == "New Chat":
                    new_title = generate_chat_title(messages)
                    update_fields.append("title = %s")
                    update_values.append(new_title)
        
        if ui_state is not None:
            update_fields.append("ui_state = %s")
            update_values.append(json.dumps(ui_state))
        
        update_fields.append("updated_at = %s")
        update_values.append(datetime.now())
        
        # Add session_id and org_id for WHERE clause
        update_values.extend([session_id, org_id, user_id])
        
        # Update chat session
        cursor.execute(f"""
            UPDATE chat_sessions 
            SET {', '.join(update_fields)}
            WHERE id = %s AND org_id = %s AND user_id = %s
        """, update_values)
        
        conn.commit()
        
        # Fetch updated session
        cursor.execute("""
            SELECT id, title, messages, created_at, updated_at,
                   CASE WHEN ui_state IS NULL THEN '{}'::jsonb ELSE ui_state END as ui_state,
                   COALESCE(status, 'active') as status
            FROM chat_sessions 
            WHERE id = %s AND org_id = %s AND user_id = %s AND is_active = true
        """, (session_id, org_id, user_id))
        
        session_data = cursor.fetchone()
        
        result = {
            'id': session_data[0],
            'title': session_data[1],
            'messages': session_data[2] if session_data[2] else [],
            'created_at': session_data[3].isoformat() if session_data[3] else None,
            'updated_at': session_data[4].isoformat() if session_data[4] else None,
            'ui_state': session_data[5] if session_data[5] else {},
            'status': session_data[6] if session_data[6] else 'active'
        }
        
        return jsonify(result), 200
        
    except Exception as e:
        logging.error(f"Error updating chat session: {e}", exc_info=True)
        return jsonify({'error': 'Failed to update chat session'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

@chat_bp.route('/sessions/<session_id>', methods=['DELETE'])
@require_permission("chat", "write")
def delete_chat_session(user_id, session_id):
    """Delete a chat session (soft delete)."""
    org_id = get_org_id_from_request()

    try:
        logging.info(f"Deleting chat session {session_id} for user {user_id}")
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        
        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
        
        # Check if session exists
        cursor.execute("""
            SELECT id FROM chat_sessions 
            WHERE id = %s AND org_id = %s AND user_id = %s AND is_active = true
        """, (session_id, org_id, user_id))
        
        if not cursor.fetchone():
            return jsonify({'error': 'Chat session not found'}), 404
        
        # Soft delete the session
        cursor.execute("""
            UPDATE chat_sessions 
            SET is_active = false, updated_at = %s
            WHERE id = %s AND org_id = %s AND user_id = %s
        """, (datetime.now(), session_id, org_id, user_id))
        
        conn.commit()

        # Delete storage files associated with this session
        # TODO: This only works for terraform files, not other files in the session
        try:
            from utils.storage.storage import get_storage_manager
            storage = get_storage_manager(user_id=user_id)
            prefix = f"users/{user_id}/{session_id}/terraform_dir/"
            deleted_count = storage.delete_files_with_prefix(prefix)
            logging.info(f"Deleted {deleted_count} storage files for session {session_id} and user {user_id}")
        except Exception as storage_exc:
            logging.error(f"Failed to delete storage files for session {session_id}: {storage_exc}")

        return jsonify({'message': 'Chat session deleted successfully'}), 200
        
    except Exception as e:
        logging.error(f"Error deleting chat session: {e}", exc_info=True)
        return jsonify({'error': 'Failed to delete chat session'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close() 

# ---------------------------------------------------------------------------
# Sharing by link. The chat's owner, or anyone the org lets read other people's
# chats (admins, and editors if allowed), turns the link on or off. A new chat
# starts with its link unless the org turned "Share chats by default" off;
# turning sharing off deletes the link. The link opens a read-only, redacted
# transcript at /share/<org>/<token>, never the chat itself. Signed-in members
# of the chat's org can open it; anyone else only when the org allows public
# links.
# ---------------------------------------------------------------------------

_SHARE_PART = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@chat_bp.route('/sessions/<session_id>/share', methods=['GET'])
@require_permission("chat", "read")
def share_chat(user_id, session_id):
    """The chat's link, if shared. For the owner and chat auditors."""
    return _share(user_id, session_id)


@chat_bp.route('/sessions/<session_id>/share', methods=['PUT'])
@require_permission("chat", "write")
def set_chat_share(user_id, session_id):
    """``{"shared": bool}`` turns the link on or off. For the owner and chat auditors."""
    return _share(user_id, session_id)


def _share(user_id, session_id):
    org_id = get_org_id_from_request()
    body = request.get_json(silent=True) if request.method == 'PUT' else None
    shared = body.get("shared") if isinstance(body, dict) else None
    if request.method == 'PUT' and not isinstance(shared, bool):
        return jsonify({'error': '`shared` must be a boolean'}), 400
    if not org_id:
        return jsonify({'error': 'Chat not found'}), 404
    changed = False
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[ChatShare]")
            cur.execute(
                """SELECT user_id, share_token FROM chat_sessions
                   WHERE id = %s AND org_id = %s AND is_active = true"""
                + (" FOR UPDATE" if request.method == 'PUT' else ""),  # two enables can't mint two tokens
                (session_id, org_id),
            )
            row = cur.fetchone()
            # Seeing a chat through its incident or action isn't enough to hand
            # it on. 404, not 403: the Share control is simply not shown.
            if not row or (row[0] != user_id and not may_audit_chats(user_id, org_id)):
                return jsonify({'error': 'Chat not found'}), 404
            token = row[1]
            if request.method == 'PUT' and shared != bool(token):
                token = secrets.token_urlsafe(32) if shared else None
                cur.execute(
                    "UPDATE chat_sessions SET share_token = %s WHERE id = %s AND org_id = %s",
                    (token, session_id, org_id),
                )
                conn.commit()
                changed = True
            # Read after the change is saved, so a failed read can't block
            # turning a link off. On this connection a failure raises, so the
            # reply is 500 rather than a public link labelled "members only".
            try:
                public = org_allows_public_links(org_id, cur)
            except Exception:
                logging.exception("[ChatShare] Could not read the public-links setting")
                public = None
        # After the connection is back in the pool: the audit takes its own.
        if changed:
            record_audit_event(org_id, user_id, "share_chat" if shared else "unshare_chat",
                               "chat_session", session_id, {}, request)
        if public is None:
            return jsonify({'error': 'Failed to read sharing'}), 500
        path = f"/share/{org_id}/{token}" if token else None
        return jsonify({'path': path, 'public': public}), 200
    except Exception:
        logging.exception("[ChatShare] Share request failed")
        return jsonify({'error': 'Failed to change sharing'}), 500


# No @require_permission: on a public link nobody is signed in, and the token
# (32 random bytes) is the proof. It still needs the internal API secret, so
# only the Next.js proxy reaches it.
@chat_bp.route('/shared/<org_id>/<token>', methods=['GET'])
def read_shared_chat(org_id, token):
    """A shared chat's redacted transcript. For a valid link the reader may not
    open, 401 (signed out) or 403 (signed in to another org), so the page can
    say how to get access. Unknown links are 404."""
    if not (_SHARE_PART.match(org_id or "") and _SHARE_PART.match(token or "") and len(token) >= 32):
        return jsonify({'error': 'Chat not found'}), 404
    reader_org = get_org_id_from_request() if request.headers.get('X-User-ID') else None
    try:
        from services.monitor.chat_audit import get_transcript
        from utils.auth.stateless_auth import _set_org_rls

        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            _set_org_rls(cur, org_id)
            cur.execute(
                "SELECT id FROM chat_sessions WHERE share_token = %s AND org_id = %s AND is_active = true",
                (token, org_id),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({'error': 'Chat not found'}), 404
            session_id = row[0]
            if reader_org != org_id and not org_allows_public_links(org_id, cur):
                # Signed in but in no org yet (mid-signup) is "not in this org", not "sign in".
                if not request.headers.get('X-User-ID'):
                    return jsonify({'error': 'Sign in to view this chat', 'code': 'sign_in'}), 401
                return jsonify({'error': 'This chat belongs to another organization', 'code': 'other_org'}), 403
            # The same redacted view an auditor gets: secrets scrubbed, tool output shaped.
            transcript = get_transcript(cur, org_id, session_id)
        if not transcript:
            return jsonify({'error': 'Chat not found'}), 404
        return jsonify({'title': transcript['chat'].get('title'), 'messages': transcript['messages'],
                        'truncated': bool(transcript['chat'].get('truncated'))}), 200
    except Exception:
        logging.exception("[ChatShare] Shared chat read failed")
        return jsonify({'error': 'Failed to load this chat'}), 500


# ---------------------------------------------------------------------------
# Message-level routes — used by MCP and any non-WebSocket client.
# Dispatches the same Celery-driven agent the WebSocket handler uses.
# ---------------------------------------------------------------------------

_MAX_MESSAGE_CHARS = 8000


@chat_bp.route('/sessions/<session_id>/messages', methods=['POST'])
@require_permission("chat", "write")
def post_chat_message(user_id, session_id):
    """Append a user message to a session and dispatch Aurora's agent.

    Returns immediately with the assigned sequence number; clients poll
    GET /sessions/<id>/messages?after=<seq> for the assistant reply.
    """
    org_id = get_org_id_from_request()
    from utils.auth import waiting_yes
    from utils.auth.viewer_run import viewer_may_run
    if org_id and not viewer_may_run(user_id, org_id):
        return jsonify({"error": "Chat isn't enabled for viewers in this organization."}), 403
    data = request.get_json(silent=True) or {}

    message = (data.get('message') or '').strip()
    mode = data.get('mode', 'chat')
    if mode not in ('chat', 'rca', 'ask', 'agent'):
        return jsonify({'error': 'invalid mode'}), 400
    if mode == 'agent' and not waiting_yes.may_change_infra(user_id):
        return jsonify({'error': 'Your role can look at infrastructure and not change it.'}), 403
    if not message:
        return jsonify({'error': 'message is required'}), 400
    if len(message) > _MAX_MESSAGE_CHARS:
        return jsonify({'error': f'message too long (max {_MAX_MESSAGE_CHARS} chars)'}), 400

    try:
        from chat.background.task import run_background_chat

        now = datetime.now()
        new_user_msg = {
            'sender': 'user',
            'text': message,
            'timestamp': now.isoformat(),
        }

        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)

                # Append directly via JSONB || so we don't read+rewrite the
                # full messages array on every turn (O(N²) over a session).
                # RETURNING gives us the new message's index for the caller.
                cursor.execute(
                    """
                    UPDATE chat_sessions
                       SET messages = COALESCE(messages, '[]'::jsonb) || %s::jsonb,
                           status = 'in_progress',
                           updated_at = %s
                     WHERE id = %s AND org_id = %s AND user_id = %s
                       AND is_active = true
                       AND COALESCE(status, 'active') != 'cancelled'
                 RETURNING jsonb_array_length(messages) - 1 AS seq
                    """,
                    (json.dumps([new_user_msg]), now, session_id, org_id, user_id),
                )
                row = cursor.fetchone()
                if not row:
                    # Either session doesn't exist or was cancelled — disambiguate.
                    cursor.execute(
                        "SELECT status FROM chat_sessions "
                        "WHERE id = %s AND org_id = %s AND user_id = %s AND is_active = true",
                        (session_id, org_id, user_id),
                    )
                    existing = cursor.fetchone()
                    if not existing:
                        return jsonify({'error': 'session not found'}), 404
                    return jsonify({'error': 'session is cancelled'}), 409
                user_seq = int(row[0])
            conn.commit()

        # `rca` and `chat` both map to ask-mode for the background agent task;
        # only `agent` mode enables execution. `ask` is read-only by design.
        task_mode = 'agent' if mode == 'agent' else 'ask'
        try:
            run_background_chat.delay(
                user_id=user_id,
                session_id=session_id,
                initial_message=message,
                trigger_metadata={'source': 'chat_messages_route', 'mode': mode},
                provider_preference=None,
                incident_id=None,
                send_notifications=False,
                mode=task_mode,
            )
        except Exception:
            # Broker unreachable — the user message is already committed and
            # the session is marked in_progress. Flip it back so it doesn't
            # appear stuck forever; the persisted message stays for context.
            logging.exception("Failed to enqueue run_background_chat for session %s", session_id)
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
                        cursor.execute(
                            "UPDATE chat_sessions SET status = 'error', updated_at = NOW() "
                            "WHERE id = %s AND org_id = %s AND user_id = %s",
                            (session_id, org_id, user_id),
                        )
                    conn.commit()
            except Exception:
                logging.exception("Failed to mark session %s as error after enqueue failure", session_id)
            return jsonify({'error': 'Failed to dispatch chat task'}), 500

        return jsonify({'session_id': session_id, 'seq': user_seq, 'status': 'in_progress'}), 202

    except Exception:
        logging.exception("Error posting chat message")
        return jsonify({'error': 'Failed to post chat message'}), 500


@chat_bp.route('/sessions/<session_id>/messages', methods=['GET'])
@limiter.exempt
@require_permission("chat", "read")
def get_chat_messages(user_id, session_id):
    """Return messages after a given sequence number plus session status.

    Used by MCP clients to poll for the assistant's reply.
    """
    org_id = get_org_id_from_request()
    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    # Negative `after` would slice from the tail and surface unrelated history.
    after = max(0, after)

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
                cursor.execute(
                    f"""
                    SELECT cs.messages,
                           COALESCE(cs.status, 'active') AS status,
                           cs.user_id, {CHAT_SCOPE_SQL}
                    FROM chat_sessions cs
                    WHERE cs.id = %s AND cs.org_id = %s AND cs.is_active = true
                    """,
                    (session_id, org_id),
                )
                row = cursor.fetchone()
                refusal = _read_refusal(user_id, org_id, row, scope_at=2)
                if refusal:
                    return refusal

                messages = row[0] or []
                status = row[1]

        total = len(messages)
        new_msgs = messages[after:] if after < total else []

        # Pull citations from the latest assistant message (if any).
        # Canonical sender for assistant rows in chat_sessions.messages is
        # 'bot'; 'aurora' is accepted for legacy/MCP-bridge symmetry.
        citations = []
        for m in reversed(messages):
            if m.get('sender') in ('bot', 'aurora') and m.get('citations'):
                citations = m['citations']
                break

        return jsonify({
            'session_id': session_id,
            'status': status,
            'seq': total,
            'messages': new_msgs,
            'citations': citations,
        }), 200

    except Exception:
        logging.exception("Error fetching chat messages")
        return jsonify({'error': 'Failed to fetch chat messages'}), 500


@chat_bp.route('/sessions/bulk-delete', methods=['DELETE'])
@require_permission("chat", "write")
def delete_all_chat_sessions(user_id):
    """Delete all chat sessions for a user (soft delete)."""
    org_id = get_org_id_from_request()

    try:
        current_session_id = request.args.get('current_session_id')
        logging.info(f"Bulk delete request - current_session_id: {current_session_id}")

        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        set_rls_context(cursor, conn, user_id, log_prefix=_LOG_PREFIX)
        
        if current_session_id:
            logging.info(f"Preserving session {current_session_id}, deleting all others")
            cursor.execute("""
                UPDATE chat_sessions 
                SET is_active = false, updated_at = %s
                WHERE org_id = %s AND user_id = %s AND is_active = true AND id != %s
            """, (datetime.now(), org_id, user_id, current_session_id))
        else:
            logging.info("No current session to preserve, deleting all sessions")
            cursor.execute("""
                UPDATE chat_sessions 
                SET is_active = false, updated_at = %s
                WHERE org_id = %s AND user_id = %s AND is_active = true
            """, (datetime.now(), org_id, user_id))
        
        deleted_count = cursor.rowcount
        logging.info(f"Deleted {deleted_count} chat sessions")
        conn.commit()
        
        if current_session_id:
            return jsonify({'message': f'Successfully deleted {deleted_count} chat sessions (preserved current session)'}), 200
        else:
            return jsonify({'message': f'Successfully deleted {deleted_count} chat sessions'}), 200
        
    except Exception as e:
        logging.error(f"Error deleting chat sessions: {e}", exc_info=True)
        return jsonify({'error': 'Failed to delete chat sessions'}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close() 



