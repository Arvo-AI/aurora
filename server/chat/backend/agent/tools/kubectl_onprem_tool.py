import json
import logging
import os
import shlex
import requests
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)


def on_prem_kubectl(
    command: str,
    cluster_id: str,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: int = 60
) -> str:
    """
    Execute kubectl command on an on-prem cluster via connected agent.

    The output can be narrowed with a pipe into grep, wc, head, tail, sort or
    uniq, e.g. "logs -n prod -l app=worker --since=1h --tail=-1 | grep -c 'status=failed'".
    Aurora applies those to what kubectl printed. Nothing else may follow a pipe,
    and ;, &&, redirection and $( ) are refused: no shell runs the command.

    Args:
        command: kubectl command (with or without 'kubectl' prefix)
        cluster_id: Target cluster ID (unique identifier)
        user_id: User context (auto-injected)
        session_id: Session context (auto-injected)
        timeout: Command timeout in seconds (default: 60)
    
    Returns:
        JSON string with execution results
    """
    if not user_id:
        return json.dumps({
            'success': False,
            'error': 'User context required',
            'chat_output': 'Authentication required',
            'command': command,
            'return_code': 1,
            'provider': 'onprem_kubectl'
        })
    
    # Normalize command
    command = command.strip()
    if command.lower().startswith('kubectl '):
        command = command[8:].strip()

    # kubectl gets the part before the first pipe; the filters after it are
    # applied below to what it printed (utils/kubectl/text_filters.py).
    from utils.kubectl.text_filters import FilterError, apply as apply_filters, parse as parse_filters
    try:
        kubectl_part, filters = parse_filters(command)
    except FilterError as refused:
        return json.dumps({
            'success': False,
            'error': str(refused),
            'chat_output': f"$ kubectl {command}\n{refused}",
            'command': f"kubectl {command}",
            'return_code': 1,
            'provider': 'onprem_kubectl',
        })

    full_command = f"kubectl {command}"

    # Ask mode only reads, as in cloud_exec. Before the gate, so nobody is asked to
    # approve what will not run. The filters are Aurora's own, so kubectl's part decides.
    from chat.backend.agent.access.mode_access_controller import ModeAccessController
    from utils.cloud.cloud_utils import get_mode_from_context
    mode = get_mode_from_context()
    if ModeAccessController.is_read_only_mode(mode):
        from utils.auth.command_policy import ask_mode_permits
        from utils.security.read_only_classifier import describe_rejection
        runs = f"kubectl {kubectl_part}"
        # The cluster agent splits on spaces and ignores quotes, so both readings count.
        refused = next((c for c in (runs, shlex.join(runs.split())) if not ask_mode_permits(user_id, c)), "")
        allowed, refusal = ModeAccessController.ensure_cloud_command_allowed(
            mode, not refused, runs, describe_rejection(refused))
        if not allowed:
            logger.info("kubectl_onprem refused in Ask mode because it is not a read")
            return json.dumps({
                'success': False,
                'error': refusal,
                'code': 'READ_ONLY_MODE',
                'chat_output': f"$ {full_command}\n{refusal}",
                'command': full_command,
                'return_code': 1,
                'provider': 'onprem_kubectl',
            })

    # Unified gate: signature + org policy + LLM judge + HITL (foreground).
    # It judges the whole pipeline, the way it was asked for.
    from utils.auth.command_gate import gate_command
    gate = gate_command(user_id=user_id, tool_name="kubectl_onprem", command=full_command, shell=False)
    if not gate.allowed:
        logger.warning("kubectl_onprem blocked for user %s (%s): %s",
                       user_id, gate.code, gate.block_reason[:200])
        return json.dumps({
            'success': False,
            'error': gate.block_reason,
            'code': gate.code,
            'chat_output': f"$ {full_command}\n{gate.block_reason}",
            'command': full_command,
            'return_code': 1,
            'provider': 'onprem_kubectl',
        })

    # Call internal API on chatbot service
    try:
        chatbot_url = os.getenv('CHATBOT_INTERNAL_URL')
        if not chatbot_url:
            return json.dumps({
                'success': False,
                'error': 'CHATBOT_INTERNAL_URL not configured',
                'chat_output': f'$ kubectl {command}\nError: CHATBOT_INTERNAL_URL environment variable not set',
                'command': f'kubectl {command}',
                'return_code': 1,
                'provider': 'onprem_kubectl'
            })
        
        response = requests.post(
            f'{chatbot_url}/internal/kubectl/execute',
            json={'user_id': user_id, 'cluster_id': cluster_id, 'command': kubectl_part, 'timeout': timeout},
            headers={'X-Internal-Secret': os.getenv('INTERNAL_API_SECRET')},
            timeout=timeout
        )
        
        # Check response status before parsing JSON
        if not response.ok:
            error_msg = f"HTTP {response.status_code}"
            try:
                error_data = response.json()
                error_msg = error_data.get('error', error_msg)
            except:
                error_msg = response.text[:200] if response.text else error_msg
            
            return json.dumps({
                'success': False,
                'error': error_msg,
                'chat_output': f'$ kubectl {command}\nError: {error_msg}',
                'command': f'kubectl {command}',
                'return_code': response.status_code,
                'provider': 'onprem_kubectl'
            })
        
        result = response.json()
    except requests.exceptions.Timeout:
        return json.dumps({
            'success': False,
            'error': 'Command execution timeout',
            'chat_output': f'$ kubectl {command}\nError: Command execution timeout',
            'command': f'kubectl {command}',
            'return_code': 1,
            'provider': 'onprem_kubectl'
        })
    except Exception as e:
        logger.error(f"Error calling chatbot internal API: {e}", exc_info=True)
        return json.dumps({
            'success': False,
            'error': f'Internal error: {str(e)}',
            'chat_output': f'$ kubectl {command}\nError: Internal error: {str(e)}',
            'command': f'kubectl {command}',
            'return_code': 1,
            'provider': 'onprem_kubectl'
        })
    
    # Format response - match cloud_exec/terminal_exec pattern
    full_command = f"kubectl {command}"
    response_data = {
        'success': result.get('success', False),
        'command': full_command,
        'final_command': full_command,
        'return_code': result.get('return_code', 1 if not result.get('success') else 0),
        'provider': 'onprem_kubectl'
    }
    
    if result.get('success') and filters:
        try:
            result['output'] = apply_filters(filters, result.get('output') or '')
        except FilterError as refused:
            result = {'success': False, 'error': str(refused)}
            response_data['success'] = False
            response_data['return_code'] = 1

    if result.get('success'):
        output = result.get('output', '').strip()
        response_data['output'] = output
        response_data['chat_output'] = f"$ {full_command}\n{output}" if output else f"$ {full_command}\n(no output)"
    else:
        error = result.get('error', 'Unknown error')
        response_data['error'] = error
        response_data['chat_output'] = f"$ {full_command}\nError: {error}"
    
    return json.dumps(response_data)


def is_kubectl_onprem_connected(user_id: str) -> bool:
    """Check if the org has an active cluster agent connection, or an uploaded kubeconfig where uploads are on."""
    if not user_id:
        return False
    try:
        from utils.db.connection_pool import db_pool
        from utils.auth.stateless_auth import set_rls_context, resolve_org_id

        org_id = resolve_org_id(user_id)
        with db_pool.get_user_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[KubectlOnprem:check]")
                cursor.execute("""
                    SELECT COUNT(*) FROM active_kubectl_connections c
                        JOIN kubectl_agent_tokens t ON c.token = t.token
                        WHERE (t.user_id = %s OR t.org_id = %s) AND c.status = 'active'
                """, (user_id, org_id))
                count = cursor.fetchone()[0]
                from utils.kubectl.uploaded_config import upload_enabled
                if not count and upload_enabled():
                    cursor.execute(
                        "SELECT COUNT(*) FROM kubeconfig_clusters WHERE org_id = %s AND is_active = TRUE", (org_id,))
                    count = cursor.fetchone()[0]
                return count > 0
    except Exception:
        logger.debug("kubectl on-prem connection check failed for user %s", user_id)
        return False
