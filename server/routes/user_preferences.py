"""User preferences API routes for stateless session management."""
import logging
from flask import Blueprint, request, jsonify
from utils.auth.stateless_auth import (
    store_user_preference,
    get_user_preference,
    get_org_id_from_request,
    get_org_id_for_user,
    store_org_preference,
    get_org_preference,
    set_rls_context,
)
from utils.notifications.slack_alert_match import SOURCE_REPLY_PREFERENCES
from utils.auth.mcp_access import is_mcp_call
from utils.auth.rbac_decorators import require_permission
from utils.auth.enforcer import enforce_with_reload
import json

from utils.notifications.person_alerts import PREFERENCE as ALERT_PREFERENCE, is_on

SOURCE_REPLY_KEYS = frozenset(SOURCE_REPLY_PREFERENCES.values())
# Switches a worker reads as true or false: anything else is refused on write, and
# a failed read or write is an error, never a default shown or a save reported.
BOOLEAN_KEYS = SOURCE_REPLY_KEYS | {
    'slack_rca_reply_in_thread',
    'slack_rca_pin_in_incident_channel',
    'slack_incident_channel_announcements',
    'slack_monitor_found_notifications',
    'slack_auto_monitor_notifications',
    ALERT_PREFERENCE,
}
ORG_SCOPED_PREFERENCE_KEYS = frozenset({
    *SOURCE_REPLY_KEYS,
    'rca_email_notifications',
    'rca_email_start_notifications',
    'action_email_notifications',
    'action_email_start_notifications',
    'rca_text_notifications',
    'rca_text_dynamic_alerting',
    'slack_investigation_start_notifications',
    'slack_investigation_complete_notifications',
    # Slack manage page: the RCA as a thread reply or its own message, whether it is
    # pinned in an incident's own channel, and the "Aurora is investigating" notice there.
    'slack_rca_reply_in_thread',
    'slack_rca_pin_in_incident_channel',
    'slack_incident_channel_announcements',
    'slack_action_start_notifications',
    'slack_action_complete_notifications',
    # Slack manage page: a post in the incidents channel when a monitor finds a problem.
    'slack_monitor_found_notifications',
    # Slack manage page: what Aurora's automatic monitors post, and the question about a service that is gone.
    'slack_auto_monitor_notifications',
    # Slack manage page: may a person with no Aurora account @mention Aurora.
    'slack_allow_unregistered',
    'google_chat_investigation_notifications',
    'pagerduty_incident_notes',
    # Text Messages page: tell the most likely person as soon as something serious breaks.
    ALERT_PREFERENCE,
})

# A person's own that a text or a token may change too.
OWN_PREFERENCE_KEYS = frozenset({'automated_rca_enabled', 'prediscovery_enabled', 'prediscovery_interval_hours'})

# Enabling grants Aurora write access to the org's paging system, so it must go
# through POST /pagerduty/notes/enable (live capability check); disabling is free.
ENABLE_VIA_DEDICATED_ENDPOINT = {
    'pagerduty_incident_notes': "Use POST /pagerduty/notes/enable to enable PagerDuty notes",
}

EDITOR_ONLY_PREFERENCE_KEYS = ORG_SCOPED_PREFERENCE_KEYS
# Letting people with no Aurora account mention Slack is an admin decision. So is
# messaging people who did not ask for it.
ADMIN_ONLY_PREFERENCE_KEYS = frozenset({'slack_allow_unregistered', ALERT_PREFERENCE})


def _unknown(preferences):
    """Error response when a text or a token sends what would be saved and change nothing: a key that is no setting,
    or a word like "off", which counts as on."""
    known = ORG_SCOPED_PREFERENCE_KEYS | OWN_PREFERENCE_KEYS
    if not is_mcp_call(request.headers):
        return None
    if not known.issuperset(preferences):
        return jsonify({"error": "There is no such setting. Nothing was changed.", "settings": sorted(known)}), 400
    if any(key != 'prediscovery_interval_hours' and not isinstance(value, bool) for key, value in preferences.items()):
        return jsonify({"error": "The value must be true or false. Nothing was changed."}), 400
    return None


def _org_pref_write_denied(user_id, keys):
    """Error response when this user cannot write these org preferences."""
    key_set = set(keys)
    admin_keys = key_set & ADMIN_ONLY_PREFERENCE_KEYS
    editor_keys = key_set & (EDITOR_ONLY_PREFERENCE_KEYS - ADMIN_ONLY_PREFERENCE_KEYS)
    if not admin_keys and not editor_keys:
        return None
    org_id = get_org_id_from_request() or get_org_id_for_user(user_id)
    if not org_id:
        return jsonify({"error": "Could not resolve organization"}), 400
    # Unlinked Slack members enter the org. Only an admin turns that on.
    if admin_keys and not enforce_with_reload(user_id, org_id, "admin", "access"):
        return jsonify({"error": "Forbidden - admin role required"}), 403
    # The other org switches are notification settings, open to editors.
    if editor_keys and not enforce_with_reload(user_id, org_id, "notification_settings", "write"):
        return jsonify({"error": "Forbidden - editor or admin role required for notification settings"}), 403
    return None

logger = logging.getLogger(__name__)

user_preferences_bp = Blueprint('user_preferences', __name__)

@user_preferences_bp.route('/api/user-preferences', methods=['GET'])
@require_permission("user_preferences", "read")
def get_user_preferences(user_id):
    """Handle user preferences retrieval."""
    key = request.args.get('key')
    if not key:
        logger.warning(f"Missing preference key for user {user_id}")
        return jsonify({"error": "Missing preference key"}), 400

    if key in ORG_SCOPED_PREFERENCE_KEYS:
        org_id = get_org_id_from_request() or get_org_id_for_user(user_id)
        value = get_org_preference(org_id, key, strict=key in BOOLEAN_KEYS) if org_id else None
        if key == ALERT_PREFERENCE and value is None:
            value = is_on(org_id)
    else:
        value = get_user_preference(user_id, key)

    logger.debug(f"Retrieved preference {key} for user {user_id}")
    return jsonify({"value": value})


@user_preferences_bp.route('/api/user-preferences', methods=['POST'])
@require_permission("user_preferences", "write")
def set_user_preferences(user_id):
    """Turn a setting on or off, for everyone: alert_most_likely_person (tell or text someone right away about an alert; admins only), rca_text_notifications (text notifications), rca_text_dynamic_alerting (dynamic alerting by text)."""
    data = request.get_json()
    key = data.get('key')
    value = data.get('value')

    if not key:
        logger.warning(f"Missing preference key for user {user_id}")
        return jsonify({"error": "Missing preference key"}), 400
    if _unknown({key: value}):
        return _unknown({key: value})

    if key in BOOLEAN_KEYS and not isinstance(value, bool):
        return jsonify({"error": f"{key} must be true or false"}), 400
    if key in ENABLE_VIA_DEDICATED_ENDPOINT and value:
        return jsonify({"error": ENABLE_VIA_DEDICATED_ENDPOINT[key]}), 400

    if key in ORG_SCOPED_PREFERENCE_KEYS:
        denied = _org_pref_write_denied(user_id, [key])
        if denied:
            return denied
        org_id = get_org_id_from_request() or get_org_id_for_user(user_id)
        store_org_preference(org_id, key, value, strict=key in BOOLEAN_KEYS)
        logger.info("Stored org preference %s", key)
    else:
        store_user_preference(user_id, key, value)
        logger.info(f"Stored preference {key} for user {user_id}")

    return jsonify({"status": "success"})

@user_preferences_bp.route('/api/clear-session', methods=['POST'])
@require_permission("user_preferences", "write")
def clear_session(user_id):
    """Clear all user session data from database."""
    try:
        from utils.db.db_utils import connect_to_db_as_user
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        set_rls_context(cursor, conn, user_id, log_prefix="[UserPrefs:clear]")

        # Clear all user preferences (session-like data)
        cursor.execute("DELETE FROM user_preferences WHERE user_id = %s", (user_id,))
        
        # Optionally clear deployment tasks
        cursor.execute("DELETE FROM deployment_tasks WHERE user_id = %s", (user_id,))
        
        conn.commit()
        logger.info(f"Cleared session data for user {user_id}")
        return jsonify({"status": "success"})
        
    except Exception as e:
        logger.error(f"Error clearing session for user {user_id}: {e}", exc_info=True)
        return jsonify({"error": "Failed to clear session"}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

@user_preferences_bp.route('/api/user-preferences/batch', methods=['GET'])
@require_permission("user_preferences", "read")
def get_batch_preferences(user_id):
    """Handle batch retrieval of user preferences."""
    keys = request.args.getlist('keys')
    
    if not keys:
        return jsonify({"error": "No keys specified"}), 400
    
    try:
        from utils.db.db_utils import connect_to_db_as_user
        conn = connect_to_db_as_user()
        cursor = conn.cursor()
        org_id = set_rls_context(cursor, conn, user_id, log_prefix="[UserPrefs:get]")

        placeholders = ','.join(['%s'] * len(keys))
        if org_id:
            cursor.execute(
                f"SELECT preference_key, preference_value, user_id FROM user_preferences "
                f"WHERE (org_id = %s OR user_id = %s) AND preference_key IN ({placeholders})",
                [org_id, user_id] + keys,
            )
            rows = cursor.fetchall()
            # Prefer user-scoped row over org-scoped row for the same key
            user_prefs: dict = {}
            org_prefs: dict = {}
            for key, value, row_user_id in rows:
                if row_user_id == user_id:
                    user_prefs[key] = value
                else:
                    org_prefs[key] = value
            results = list({**org_prefs, **user_prefs}.items())
        else:
            cursor.execute(
                f"SELECT preference_key, preference_value FROM user_preferences "
                f"WHERE user_id = %s AND preference_key IN ({placeholders})",
                [user_id] + keys,
            )
            results = cursor.fetchall()
        
        preferences = {}
        for key, value in results:
            if value is not None:
                if isinstance(value, str):
                    try:
                        preferences[key] = json.loads(value)
                    except json.JSONDecodeError:
                        preferences[key] = value
                else:
                    preferences[key] = value
            else:
                preferences[key] = None
        
        for key in keys:
            if key not in preferences:
                preferences[key] = None
        
        logger.debug(f"Retrieved {len(preferences)} preferences for user {user_id}")
        return jsonify({"preferences": preferences})
        
    except Exception as e:
        logger.error(f"Error retrieving batch preferences for user {user_id}: {e}")
        return jsonify({"error": "Failed to retrieve preferences"}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()


@user_preferences_bp.route('/api/user-preferences/batch', methods=['POST'])
@require_permission("user_preferences", "write")
def set_batch_preferences(user_id):
    """Handle batch storage of user preferences."""
    data = request.get_json()
    preferences = data.get('preferences', {})

    if not isinstance(preferences, dict):
        return jsonify({"error": "preferences must be a dictionary"}), 400
    if _unknown(preferences):
        return _unknown(preferences)

    for key, value in preferences.items():
        if key in BOOLEAN_KEYS and not isinstance(value, bool):
            return jsonify({"error": f"{key} must be true or false"}), 400
        if key in ENABLE_VIA_DEDICATED_ENDPOINT and value:
            return jsonify({"error": ENABLE_VIA_DEDICATED_ENDPOINT[key]}), 400

    denied = _org_pref_write_denied(user_id, preferences.keys())
    if denied:
        return denied

    try:
        org_id = None
        for key, value in preferences.items():
            if key in ORG_SCOPED_PREFERENCE_KEYS:
                if not org_id:
                    org_id = get_org_id_from_request() or get_org_id_for_user(user_id)
                if org_id:
                    store_org_preference(org_id, key, value, strict=key in BOOLEAN_KEYS)
            else:
                store_user_preference(user_id, key, value)

        logger.info(f"Stored {len(preferences)} preferences for user {user_id}")
        return jsonify({"status": "success", "count": len(preferences)})
    except Exception as e:
        logger.error(f"Error storing batch preferences for user {user_id}: {e}")
        return jsonify({"error": "Failed to store preferences"}), 500

@user_preferences_bp.route('/api/terraform/clear-state', methods=['POST'])
@require_permission("incidents", "write")
def clear_terraform_state(user_id):
    """
    Clear Terraform state files for the current user.
    This removes terraform.tfstate, .terraform.lock.hcl, and .terraform directory.
    """
    try:
        logger.info(f"Clearing Terraform state for user {user_id}")
        
        # Import the required functions
        from chat.backend.agent.tools.iac.iac_write_tool import get_terraform_directory
        
        # Get user's terraform directory (without session_id to get the user-level directory)
        user_terraform_dir = get_terraform_directory(user_id)
        
        # Check for state files in all session directories and the user directory itself
        files_existed = []
        all_cleared_files = []
        
        # Check user-level directory first (for backward compatibility)
        for file_name, file_path in [
            ("terraform.tfstate", user_terraform_dir / "terraform.tfstate"),
            (".terraform.lock.hcl", user_terraform_dir / ".terraform.lock.hcl"),
            (".terraform directory", user_terraform_dir / ".terraform")
        ]:
            if file_path.exists():
                files_existed.append(file_name)
        
        # Check all session directories
        if user_terraform_dir.exists():
            for session_dir in user_terraform_dir.glob("session_*"):
                if session_dir.is_dir():
                    for file_name, file_path in [
                        ("terraform.tfstate", session_dir / "terraform.tfstate"),
                        (".terraform.lock.hcl", session_dir / ".terraform.lock.hcl"),
                        (".terraform directory", session_dir / ".terraform")
                    ]:
                        if file_path.exists():
                            session_relative_name = f"{session_dir.name}/{file_name}"
                            files_existed.append(session_relative_name)
        
        if not files_existed:
            return jsonify({
                "success": True,
                "message": "No Terraform state files found to clear",
                "files_cleared": []
            }), 200
        
        # Force clear all Terraform state files
        try:
            import shutil
            
            # Clear user-level files first (for backward compatibility)
            for file_name, file_path in [
                ("terraform.tfstate", user_terraform_dir / "terraform.tfstate"),
                (".terraform.lock.hcl", user_terraform_dir / ".terraform.lock.hcl"),
                (".terraform directory", user_terraform_dir / ".terraform")
            ]:
                if file_path.exists():
                    if file_path.is_dir():
                        shutil.rmtree(file_path)
                    else:
                        file_path.unlink()
                    all_cleared_files.append(file_name)
                    logger.info(f"Manually cleared user-level {file_name}")
            
            # Clear all session directories
            if user_terraform_dir.exists():
                for session_dir in user_terraform_dir.glob("session_*"):
                    if session_dir.is_dir():
                        for file_name, file_path in [
                            ("terraform.tfstate", session_dir / "terraform.tfstate"),
                            (".terraform.lock.hcl", session_dir / ".terraform.lock.hcl"),
                            (".terraform directory", session_dir / ".terraform")
                        ]:
                            if file_path.exists():
                                if file_path.is_dir():
                                    shutil.rmtree(file_path)
                                else:
                                    file_path.unlink()
                                session_relative_name = f"{session_dir.name}/{file_name}"
                                all_cleared_files.append(session_relative_name)
                                logger.info(f"Manually cleared {session_relative_name}")
            
            logger.info(f"Successfully cleared Terraform state for user {user_id}: {', '.join(all_cleared_files)}")
            
            return jsonify({
                "success": True,
                "message": f"Successfully cleared Terraform state files: {', '.join(all_cleared_files)}",
                "files_cleared": all_cleared_files
            }), 200
            
        except Exception as clear_error:
            logger.error(f"Error clearing Terraform state files for user {user_id}: {clear_error}", exc_info=True)
            return jsonify({
                "success": False,
                "error": "Failed to clear some Terraform state files"
            }), 500
        
    except Exception as e:
        logger.error(f"Error in clear_terraform_state endpoint: {e}", exc_info=True)
        return jsonify({
            "success": False,
            "error": "An unexpected error occurred while clearing Terraform state"
        }), 500