import json
import logging
import os
from utils.terminal.isolation import pod_isolation_enabled
import re
import shlex
import shutil
import subprocess
import tempfile
import contextlib
import contextvars
import secrets
from utils.terminal.terminal_run import terminal_run
import time
import requests
from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
from typing import Optional, Tuple
from langchain_core.tools import StructuredTool
from pathlib import Path

# Home directory for isolated subprocess environments.
# Terminal pods (Dockerfile-user-terminal) create 'appuser' at /home/appuser.
# The server container (Dockerfile) creates 'app' at /home/app.
# In local dev (no pod isolation), use the actual process home so cloud CLIs
# can write config/cache files (.kube, .azure, .config/gcloud, etc.).
_POD_ISOLATION = pod_isolation_enabled()
_ISOLATED_HOME = "/home/appuser" if _POD_ISOLATION else str(Path.home())

from utils.auth.cloud_auth import generate_contextual_access_token
from utils.auth.cloud_auth import generate_azure_access_token
from utils.cloud import azure_login_cache
from utils.secrets.secret_ref_utils import get_user_token_data, get_token_owner_id
from connectors.oci_connector.exec_env import (
    OciRefused, build_oci_env, finish_oci_result, join_continued_lines, parse_oci_command,
)
from .bq_exec import bq_command_timeout, bq_query_location, bq_query_project, explain_bq_timeout, prepare_bq_exec
from .output_sanitizer import sanitize_command_output, filter_error_messages, truncate_json_fields
from .cloud_provider_utils import determine_target_provider_from_context
from chat.backend.agent.prompt.prompt_builder import CLOUD_EXEC_PROVIDERS
from chat.backend.agent.access import ModeAccessController
from utils.cloud.cloud_utils import get_mode_from_context
# Ask-mode read-only gate. Re-exported here because callers (and tests) have
# always imported it from this module.
from utils.security.read_only_classifier import (  # noqa: F401
    describe_rejection,
    is_read_only_command,
)
from utils.security import vercel_cli_grammar
from utils.auth.command_policy import ask_mode_permits
from utils.log_sanitizer import hash_for_log


def connector_call_denied(user_id: str, provider: str, account_id: Optional[str], command: str) -> Optional[str]:
    """JSON refusal when this caller cannot use the connector, else None.

    Runs after the command guardrail and before any cloud login.
    """
    from utils.auth.connector_access import denial_text, may_use

    # A blank account asks about the connector as a whole.
    if may_use(user_id, provider, str(account_id or "")):
        return None
    logger.info("cloud_exec connector denied provider=%s", provider)
    return json.dumps({
        "success": False,
        "error": denial_text(user_id, provider),
        "code": "CONNECTOR_DENIED",
        "final_command": command,
        "provider": provider,
    })


def _normalize_cloud_exec_provider(raw: Optional[str]) -> str:
    """Turn CLI nicknames (e.g. gcloud, az) into the standard provider id from CLOUD_EXEC_PROVIDERS."""
    p = (raw or "").strip().lower()
    if p == "gcloud":
        return "gcp"
    if p == "az":
        return "azure"
    if p == "amazon":
        return "aws"
    if p == "scw":
        return "scaleway"
    if p in ("fly", "flyctl"):
        return "flyio"
    if p == "vc":
        return "vercel"
    if p in ("oracle", "oraclecloud"):
        return "oci"
    return p


# --------------------------------------------------------------------------------------
# --------------------------------------------------------------------------------------
# Token counting utility (delegates to LLMUsageTracker for context management only)
# --------------------------------------------------------------------------------------
def count_tokens(text: str, model: str = "gpt-4o") -> int:
    """Count tokens in text using LLMUsageTracker (for context management, not billing)."""
    return LLMUsageTracker.count_tokens(text, model)


logger = logging.getLogger(__name__)


def _extract_serial_port_pagination_hint(stderr_text: str) -> Optional[str]:
    """
    Detect gcloud serial-port pagination hints so we can surface them as context
    instead of treating them as errors.
    """
    if not stderr_text:
        return None
    
    for line in stderr_text.splitlines():
        lowered = line.lower()
        if "get-serial-port-output" in lowered and "--start=" in lowered:
            return line.strip()
    return None


def _sanitize_no_truncate(output: str) -> str:
    """
    Sanitize output for WebSocket transmission without truncating.
    Specifically used for serial-port logs where full output is desired.
    """
    if not output:
        return output
    try:
        ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
        cleaned = ansi_escape.sub('', output)
        cleaned = cleaned.replace('\x00', '')
        cleaned = cleaned.encode('utf-8', errors='replace').decode('utf-8')
        return cleaned
    except Exception:
        return "[content sanitized due to encoding error]"


def check_cli_availability(cli_tool: str) -> bool:
    """Check if a CLI tool is available in the system PATH."""
    try:
        # Use 'which' on Unix-like systems or 'where' on Windows to check if command exists
        check_cmd = ["which", cli_tool] if os.name != 'nt' else ["where", cli_tool]
        result = terminal_run(
            check_cmd,
            capture_output=True,
            text=True,
            timeout=5,
            trusted=True
        )
        return result.returncode == 0
    except Exception:
        # Fallback: try to run the command with --version
        try:
            result = terminal_run(
                [cli_tool, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                trusted=True
            )
            return result.returncode == 0
        except Exception:
            return False

# OLD GLOBAL AZURE FUNCTION REMOVED - Use setup_azure_environment_isolated() instead


def _credential_setup_error(fallback: str) -> str:
    """Name the secrets backend when it, rather than the provider, is the problem.

    Every provider's credentials are read through the same backend, so an outage
    there fails them all at once. Thin wrapper kept so the provider setup paths
    below don't each import from utils.secrets.
    """
    from utils.secrets import credential_error_message

    return credential_error_message(fallback)


def _credential_setup_failure(fallback: str, command: str, requires_connection: bool = False) -> str:
    """Build the JSON error payload for a provider whose credential setup failed.

    `requires_connection` drives a "connect your account" prompt in the UI, which
    is actively misleading during a secrets-backend outage: the connector is fine
    and reconnecting cannot help, so the flag is dropped in that case.
    """
    message = _credential_setup_error(fallback)
    payload = {"error": message, "final_command": command}
    # Message unchanged means the backend is healthy, so this really is a
    # missing/invalid credential and the reconnect prompt is correct.
    if requires_connection and message == fallback:
        payload["requires_connection"] = True
    return json.dumps(payload)


def setup_azure_environment_isolated(user_id: str, subscription_id: str | None = None):
    """Set up Azure environment with isolated credentials - NO global state modification."""
    try:
        logger.info("Setting up isolated Azure environment...")
        
        current_mode = get_mode_from_context()
        azure_creds = generate_azure_access_token(user_id, subscription_id, mode=current_mode)
        access_token = azure_creds["access_token"]
        subscription_id = azure_creds["subscription_id"]
        tenant_id = azure_creds["tenant_id"]
        client_id = azure_creds.get("client_id")
        client_secret = azure_creds.get("client_secret")

        if not all([tenant_id, client_id, client_secret]):
            raise ValueError("Incomplete Azure credentials for CLI authentication")
        
        # BUILD ISOLATED ENVIRONMENT - NO global os.environ modification!
        # Always hand back a private, empty AZURE_CONFIG_DIR: `az login` writes auth
        # state to disk and this function has callers (discovery) that delete the
        # directory they are given. The caller owns the tempdir and must remove it.
        # cloud_exec may swap it for a shared cached login via azure_login_cache.attach,
        # which removes this private one; nothing here knows about the cache.
        config_dir = tempfile.mkdtemp(prefix="aurora-az-")
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "AZURE_CLIENT_ID": str(client_id),
            "AZURE_CLIENT_SECRET": str(client_secret),
            "AZURE_TENANT_ID": str(tenant_id),
            "AZURE_CONFIG_DIR": config_dir,
            # kubelogin reads these when converting an Entra AKS kubeconfig to
            # service-principal auth; without them it falls back to devicecode,
            # which is interactive and cannot work headless.
            "AAD_SERVICE_PRINCIPAL_CLIENT_ID": str(client_id),
            "AAD_SERVICE_PRINCIPAL_CLIENT_SECRET": str(client_secret),
        }
        
        # argv, not a string: the secret must never be re-lexed. Interpolating it into
        # a command string and calling shlex.split() on it later silently truncates a
        # secret containing a space and raises on one containing a quote.
        auth_argv = [
            "az", "login", "--service-principal",
            "--username", str(client_id),
            "--password", str(client_secret),
            "--tenant", str(tenant_id),
            "--output", "none",
        ]

        logger.info(f"Azure isolated environment configured for subscription: {subscription_id} (auth argv built with --password [REDACTED])")
        
        return True, subscription_id, "service_principal", isolated_env, auth_argv
        
    except Exception as e:
        logger.error(f"Failed to setup Azure environment: {e}")
        return False, None, None, None, None


def _get_region_for_account(user_id: str, account_id: str) -> Optional[str]:
    """Look up the region for a specific AWS account connection."""
    from utils.db.connection_utils import get_all_user_aws_connections
    for conn in get_all_user_aws_connections(user_id):
        if conn.get("account_id") == account_id:
            region = conn.get("region")
            if not region:
                logger.warning(
                    "No region stored for account %s (user %s), falling back to us-east-1",
                    account_id, user_id,
                )
                return "us-east-1"
            return region
    return None


def setup_aws_environment_isolated(user_id: str, selected_region: str | None = None, target_account_id: str | None = None):
    """Set up AWS environment with isolated credentials - NO global state modification."""
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated AWS environment...")
        
        # ------------------------------------------------------------------
        # NEW WORKSPACE-ONLY FLOW – no static credential lookup.
        # ------------------------------------------------------------------

        try:
            # Single source of truth: read from user_connections
            from utils.db.connection_utils import get_user_aws_connection
            from utils.workspace.workspace_utils import resolve_connection_external_id
            from utils.aws.aws_sts_client import assume_workspace_role
            from utils.aws.aws_session_policies import get_read_only_session_policy

            if target_account_id:
                from utils.db.connection_utils import get_all_user_aws_connections
                aws_conn = None
                for c in get_all_user_aws_connections(user_id):
                    if c.get("account_id") == target_account_id:
                        aws_conn = c
                        break
                if not aws_conn:
                    logger.error("No AWS connection found for account %s", target_account_id)
                    return False, None, None, None
            else:
                aws_conn = get_user_aws_connection(user_id)
            if not aws_conn or not aws_conn.get('role_arn'):
                logger.error("User %s does not have an active AWS connection", hash_for_log(user_id))
                return False, None, None, None

            conn_region = aws_conn.get("region")
            if conn_region and not selected_region:
                selected_region = conn_region

            # ExternalId must come from the workspace that owns this connection,
            # not the caller's -- org-shared connectors make those differ.
            external_id = resolve_connection_external_id(aws_conn, user_id)
            if not external_id:
                logger.error(
                    "Could not resolve AWS ExternalId for account %s (user %s)",
                    hash_for_log(str(aws_conn.get("account_id"))), hash_for_log(user_id),
                )
                return False, None, None, None

            workspace_id = aws_conn["workspace_id"]

            current_mode = get_mode_from_context()
            from utils.auth.connector_access import credentials_for_user, select_aws_role
            ask_mode = ModeAccessController.is_read_only_mode(current_mode)
            role_arn, use_session_policy = select_aws_role(
                aws_conn,
                credentials_for_user(user_id, "aws", str(aws_conn.get("account_id") or "")),
                ask_mode,
            )
            # No grant for this account: the role cannot use it.
            if not role_arn:
                logger.info(
                    "AWS account %s is not granted to this role",
                    hash_for_log(str(aws_conn.get("account_id"))),
                )
                return False, None, None, None
            session_policy = get_read_only_session_policy() if use_session_policy else None

            sts_creds = assume_workspace_role(
                role_arn=role_arn,
                external_id=external_id,
                workspace_id=workspace_id,
                region=selected_region or "us-east-1",
                session_policy=session_policy,
                user_id=user_id,
            )

            aws_credentials = {
                "aws_access_key_id": sts_creds["accessKeyId"],
                "aws_secret_access_key": sts_creds["secretAccessKey"],
                "aws_session_token": sts_creds["sessionToken"],
                # Always include region list for downstream selection
                "aws_regions": [selected_region or "us-east-1"],
            }

            logger.info(
                "Assumed workspace role for %s in region %s",
                hash_for_log(str(workspace_id)),
                selected_region or "us-east-1",
            )

        except Exception as e:
            logger.error("Failed to obtain AWS workspace credentials: %s", e)
            return False, None, None, None
        
        access_key_id = aws_credentials['aws_access_key_id']
        secret_access_key = aws_credentials['aws_secret_access_key']
        session_token = aws_credentials.get('aws_session_token')
        
        # Get regions - use selected_region if provided, otherwise use first from stored regions
        regions = aws_credentials.get('aws_regions', ['us-east-1'])
        if isinstance(regions, list) and regions:
            if selected_region and selected_region in regions:
                region = selected_region
            else:
                region = regions[0]
        else:
            region = selected_region or 'us-east-1'
        
        logger.info(f"Using AWS region: {region}")
        
        # BUILD ISOLATED ENVIRONMENT - NO global os.environ modification!
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "AWS_ACCESS_KEY_ID": str(access_key_id),
            "AWS_SECRET_ACCESS_KEY": str(secret_access_key),
        }
        if session_token:
            isolated_env["AWS_SESSION_TOKEN"] = str(session_token)
            # Legacy var for some AWS CLI versions
            isolated_env["AWS_SECURITY_TOKEN"] = str(session_token)

        # Ensure region is available to CLI/SDK
        isolated_env["AWS_DEFAULT_REGION"] = region
        
        # Validate credentials by making a test call to AWS STS.
        # Use a botocore session with config/credentials files pointed at /dev/null
        # so boto3 doesn't pick up stale profile state from disk.
        try:
            import boto3
            import botocore.session
            from botocore.config import Config
            
            sts_start = time.perf_counter()
            
            botocore_sess = botocore.session.Session()
            botocore_sess.set_config_variable('config_file', '/dev/null')
            botocore_sess.set_config_variable('credentials_file', '/dev/null')
            
            session = boto3.Session(
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                aws_session_token=session_token if session_token else None,
                region_name=region,
                botocore_session=botocore_sess,
            )
            
            # Create a config to avoid profile issues
            config = Config(
                region_name=region,
                signature_version='v4',
                retries={'max_attempts': 3}
            )
            
            sts = session.client('sts', config=config, use_ssl=True)
            identity = sts.get_caller_identity()
            logger.info(f"TIME: AWS STS validation took {time.perf_counter() - sts_start:.2f}s")
            
            account_id = identity['Account']
            user_arn = identity.get('Arn', 'Unknown')
            logger.info(f"Successfully validated AWS credentials for account: {account_id}")
            logger.info(f"User ARN: {user_arn}")

            # Stash account ID in isolated env for downstream display without extra calls
            try:
                isolated_env["AURORA_AWS_ACCOUNT_ID"] = str(account_id)
            except Exception as env_err:
                logger.debug(f"Could not store AWS account ID in isolated_env: {env_err}")

            # Also attempt to resolve a friendly account alias (optional)
            try:
                iam = session.client('iam', config=config, use_ssl=True)
                alias_resp = iam.list_account_aliases(MaxItems=1)
                aliases = alias_resp.get('AccountAliases', [])
                if isinstance(aliases, list) and aliases:
                    isolated_env["AURORA_AWS_ACCOUNT_ALIAS"] = str(aliases[0])
            except Exception as alias_err:
                logger.info(f"Could not resolve AWS account alias: {alias_err}")
        except Exception as e:
            logger.error(f"AWS credentials validation failed: {e}")
            return False, None, None, None
        
        logger.info(f"AWS isolated environment configured for region: {region}")
        logger.info(f"TIME: setup_aws_environment_isolated completed in {time.perf_counter() - fn_start:.2f}s")
        
        return True, region, "access_key", isolated_env
        
    except Exception as e:
        logger.error(f"Failed to setup AWS environment: {e}")
        return False, None, None, None


def setup_aws_environments_all_accounts(user_id: str):
    """Assume roles across all connected AWS accounts and return credential dicts.

    Returns a list of dicts, each containing:
        - account_id
        - region
        - credentials (accessKeyId, secretAccessKey, sessionToken)
        - isolated_env (ready-to-use env dict for subprocess calls)

    Failed accounts are logged and skipped; the caller receives only the
    accounts that were successfully assumed.
    """
    from utils.db.connection_utils import get_all_user_aws_connections
    from utils.workspace.workspace_utils import resolve_connection_external_id
    from utils.aws.aws_sts_client import assume_workspace_role
    from utils.aws.aws_session_policies import get_read_only_session_policy

    connections = get_all_user_aws_connections(user_id)
    if not connections:
        logger.warning("No active AWS connections for user %s", hash_for_log(user_id))
        return []

    current_mode = get_mode_from_context()
    ask_mode = ModeAccessController.is_read_only_mode(current_mode)
    from utils.auth.connector_access import access_for, select_aws_role
    access = access_for(user_id)

    account_envs = []
    for conn in connections:
        account_id = conn.get("account_id")
        region = conn.get("region") or "us-east-1"
        role_arn, use_session_policy = select_aws_role(
            conn, access.credentials("aws", str(account_id or "")), ask_mode,
        )
        session_policy = get_read_only_session_policy() if use_session_policy else None

        if not role_arn:
            logger.warning("Skipping account %s – not granted to this role", account_id)
            continue

        # Each account's ExternalId belongs to the workspace that registered it
        external_id = resolve_connection_external_id(conn, user_id)
        if not external_id:
            logger.warning("Skipping account %s – could not resolve ExternalId", account_id)
            continue

        try:
            creds = assume_workspace_role(
                role_arn=role_arn,
                external_id=external_id,
                workspace_id=conn["workspace_id"],
                region=region,
                session_policy=session_policy,
                user_id=user_id,
            )
        except Exception as e:
            logger.error("Failed to assume role for account %s: %s", account_id, e)
            continue

        isolated_env = {
            "AWS_ACCESS_KEY_ID": creds["accessKeyId"],
            "AWS_SECRET_ACCESS_KEY": creds["secretAccessKey"],
            "AWS_SESSION_TOKEN": creds["sessionToken"],
            "AWS_DEFAULT_REGION": region,
            "AWS_REGION": region,
            "PATH": os.environ.get("PATH", ""),
        }

        account_envs.append({
            "account_id": account_id,
            "region": region,
            "credentials": creds,
            "isolated_env": isolated_env,
        })

    logger.info(
        "Assumed roles for %d / %d accounts for user %s",
        len(account_envs), len(connections), hash_for_log(user_id),
    )
    return account_envs


# Cache of per-user SA credentials file paths. Without an explicit
# GOOGLE_APPLICATION_CREDENTIALS source, gcloud retries on API errors fall
# through to Application Default Credentials, which probes the (unreachable)
# GCE metadata server and can inflate a ~1s 403 into a 60s timeout. Writing
# the SA JSON once per user and pointing GOOGLE_APPLICATION_CREDENTIALS at it
# gives gcloud a concrete, refreshable credential source.
_sa_adc_file_cache: dict[str, str] = {}


def _get_sa_adc_file(user_id: str) -> Optional[str]:
    """Return a tempfile path containing the user's SA JSON (cached per user)."""
    cached = _sa_adc_file_cache.get(user_id)
    if cached and os.path.exists(cached):
        return cached
    try:
        from utils.auth.token_management import get_token_data
        from connectors.gcp_connector.auth import GCP_AUTH_TYPE_SA, get_gcp_auth_type
        token_data = get_token_data(user_id, "gcp")
        if not token_data or get_gcp_auth_type(token_data) != GCP_AUTH_TYPE_SA:
            return None
        sa_json = token_data.get("service_account_json")
        if not sa_json:
            return None
        # Sanity-check that the stored JSON parses before writing it.
        json.loads(sa_json)
        fd, path = tempfile.mkstemp(suffix=".json", prefix="gcp_sa_adc_")
        with os.fdopen(fd, "w") as f:
            f.write(sa_json)
        _sa_adc_file_cache[user_id] = path
        logger.info("Wrote SA ADC file for local GCP tooling")
        return path
    except Exception as e:
        logger.warning("Failed to write SA ADC file (error_type=%s)", type(e).__name__)
        return None


def setup_gcp_environment_isolated(user_id: str, selected_project_id: str | None = None, provider_preference: str | None = None):
    """Set up GCP environment with isolated credentials - NO global state modification."""
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated GCP environment...")

        token_start = time.perf_counter()
        current_mode = get_mode_from_context()
        token_resp = generate_contextual_access_token(
            user_id,
            selected_project_id=selected_project_id,
            override_provider=provider_preference,
            mode=current_mode,
        )
        logger.info(f"TIME: generate_contextual_access_token took {time.perf_counter() - token_start:.2f}s")
        access_token = token_resp["access_token"]
        project_id = token_resp["project_id"]
        sa_email = token_resp["service_account_email"]
        from connectors.gcp_connector.auth import GCP_AUTH_TYPE_SA
        is_sa_mode = token_resp.get("auth_type") == GCP_AUTH_TYPE_SA
        auth_method = "service_account" if is_sa_mode else "impersonated"

        # Use an ephemeral temp directory for CLOUDSDK_CONFIG so no per-user
        # on-disk gcloud state persists across invocations.  Each call gets its
        # own directory; the OS reclaims it when the process exits (or earlier
        # when the caller explicitly calls shutil.rmtree on _gcloud_tmpdir).
        import atexit, shutil as _shutil
        cloudsdk_config_dir = tempfile.mkdtemp(prefix=f".gcloud-{user_id}-")
        try:
            # Write a minimal properties file so gcloud sees an active account.
            # Without this, gcloud config config-helper (called by
            # gke-gcloud-auth-plugin on every kubectl invocation) exits with
            # "You do not currently have an active account selected" even when
            # GOOGLE_OAUTH_ACCESS_TOKEN is set, because gcloud still validates
            # that core/account is populated before resolving the token.
            properties_path = os.path.join(cloudsdk_config_dir, "properties")
            account_identity = sa_email if sa_email else "aurora-discovery@local"
            fd = os.open(properties_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as _pf:
                # project lets `bq` pick up a default via `gcloud config list`
                # when the command itself has no --project_id.
                lines = ["[core]", f"account = {account_identity}"]
                if project_id:
                    lines.append(f"project = {project_id}")
                _pf.write("\n".join(lines) + "\n")
        except OSError as mkdir_err:
            logger.warning(
                "GCP isolated env: could not write CLOUDSDK_CONFIG properties (error_type=%s)",
                type(mkdir_err).__name__,
            )
            _shutil.rmtree(cloudsdk_config_dir, ignore_errors=True)
            return False, None, None, None

        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "GOOGLE_OAUTH_ACCESS_TOKEN": access_token,
            "CLOUDSDK_AUTH_ACCESS_TOKEN": access_token,
            "GOOGLE_CLOUD_PROJECT": project_id,
            "CLOUDSDK_CONFIG": cloudsdk_config_dir,
            # The properties file above is on this service's own disk. With pod
            # isolation the command runs in another pod that never sees it, so
            # the account and project travel as environment too.
            "CLOUDSDK_CORE_ACCOUNT": account_identity,
            # Expose the temp dir path so callers can clean up after use.
            "_gcloud_tmpdir": cloudsdk_config_dir,
        }
        if project_id:
            isolated_env["CLOUDSDK_CORE_PROJECT"] = project_id
        if is_sa_mode:
            # Point gcloud at a concrete ADC source so it doesn't fall through
            # to GCE metadata-server probing when the access token hits a 403
            # (that probe hangs in non-GCE environments and turns fast API
            # errors into 60s timeouts).
            adc_file = _get_sa_adc_file(user_id)
            if adc_file:
                isolated_env["GOOGLE_APPLICATION_CREDENTIALS"] = adc_file
        else:
            # OAuth mode: set gcloud to impersonate Aurora's per-user SA so
            # API calls run as that SA identity. SA mode skips this because
            # the uploaded key already IS the working identity.
            isolated_env["CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"] = sa_email
            isolated_env["CLOUDSDK_IMPERSONATE_SERVICE_ACCOUNT"] = sa_email

        logger.info("GCP isolated environment configured (%s)", auth_method)
        logger.info("TIME: setup_gcp_environment_isolated completed in %.2fs", time.perf_counter() - fn_start)

        # Safety-net: register an atexit handler so the tmpdir is always
        # removed even if the caller forgets to clean it up.  This covers
        # every call-site, not just discovery_service.py.
        atexit.register(_shutil.rmtree, cloudsdk_config_dir, ignore_errors=True)

        return True, project_id, auth_method, isolated_env

    except Exception as e:
        logger.error(f"Failed to generate SA access token: {e}")
        return False, None, None, None


def setup_ovh_environment_isolated(user_id: str, selected_project_id: str | None = None):
    """Set up OVH environment with isolated credentials - NO global state modification."""
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated OVH environment...")

        # Get OVH token data from database
        token_data = get_user_token_data(user_id, 'ovh')

        if not token_data:
            logger.error("No OVH credentials found for user")
            return False, None, None, None

        access_token = token_data.get('access_token')
        endpoint = token_data.get('endpoint', 'ovh-us')
        expires_at = token_data.get('expires_at', 0)
        refresh_token = token_data.get('refresh_token')
        project_id = selected_project_id or token_data.get('projectId')

        # Check if token is expired (with 5-minute buffer)
        current_time = int(time.time())
        if expires_at and current_time >= (expires_at - 300):
            logger.info("OVH access token expired or expiring soon, attempting refresh...")
            if refresh_token:
                # Attempt to refresh the token
                try:
                    from connectors.ovh_connector.oauth2_config import get_oauth2_config
                    oauth2_config = get_oauth2_config()
                    client_config = oauth2_config.get(endpoint, {})
                    
                    # OVH token refresh endpoint
                    token_endpoints = {
                        'ovh-eu': 'https://www.ovh.com/auth/oauth2/token',
                        'ovh-us': 'https://us.ovhcloud.com/auth/oauth2/token',
                        'ovh-ca': 'https://ca.ovhcloud.com/auth/oauth2/token',
                    }
                    token_url = token_endpoints.get(endpoint, token_endpoints['ovh-us'])
                    
                    refresh_response = requests.post(
                        token_url,
                        data={
                            'grant_type': 'refresh_token',
                            'refresh_token': refresh_token,
                            'client_id': client_config.get('client_id'),
                            'client_secret': client_config.get('client_secret'),
                        },
                        headers={'Content-Type': 'application/x-www-form-urlencoded'},
                        timeout=30
                    )
                    
                    if refresh_response.ok:
                        new_token_data = refresh_response.json()
                        access_token = new_token_data.get('access_token')
                        new_expires_in = new_token_data.get('expires_in', 3600)
                        new_refresh_token = new_token_data.get('refresh_token', refresh_token)
                        
                        # Update stored tokens
                        from utils.auth.stateless_auth import store_tokens_in_db
                        updated_storage = {
                            "endpoint": endpoint,
                            "client_id": client_config.get('client_id'),
                            "access_token": access_token,
                            "token_type": new_token_data.get('token_type', 'Bearer'),
                            "expires_at": int(time.time()) + new_expires_in,
                            "refresh_token": new_refresh_token,
                            "auth_method": "authorization_code",
                        }
                        if project_id:
                            updated_storage["projectId"] = project_id
                        owner_id = get_token_owner_id(user_id, "ovh")
                        store_tokens_in_db(owner_id, updated_storage, 'ovh')
                        logger.info("Successfully refreshed OVH access token")
                    else:
                        logger.error(f"Failed to refresh OVH token: {refresh_response.status_code}")
                        return False, None, None, None
                except Exception as refresh_err:
                    logger.error(f"Error refreshing OVH token: {refresh_err}")
                    return False, None, None, None
            else:
                logger.error("OVH token expired and no refresh token available")
                return False, None, None, None

        if not access_token:
            logger.error("No OVH access token available")
            return False, None, None, None

        # Map endpoint to OVH API endpoint format
        endpoint_map = {
            'ovh-eu': 'ovh-eu',
            'ovh-us': 'ovh-us',
            'ovh-ca': 'ovh-ca',
        }
        ovh_endpoint = endpoint_map.get(endpoint, 'ovh-us')

        # BUILD ISOLATED ENVIRONMENT - NO global os.environ modification!
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "OVH_ACCESS_TOKEN": access_token,
            "OVH_ENDPOINT": ovh_endpoint,
        }
        
        # Add default project if available
        if project_id:
            isolated_env["OVH_CLOUD_PROJECT_SERVICE"] = project_id

        logger.info(f"OVH isolated environment configured for endpoint: {ovh_endpoint}")
        logger.info(f"TIME: setup_ovh_environment_isolated completed in {time.perf_counter() - fn_start:.2f}s")

        return True, project_id, "oauth2_access_token", isolated_env

    except Exception as e:
        logger.error(f"Failed to setup OVH environment: {e}")
        return False, None, None, None


def setup_scaleway_environment_isolated(user_id: str, selected_project_id: str | None = None):
    """Set up Scaleway environment with isolated credentials - NO global state modification."""
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated Scaleway environment...")

        # Get Scaleway token data from database
        token_data = get_user_token_data(user_id, 'scaleway')

        if not token_data:
            logger.error("No Scaleway credentials found for user")
            return False, None, None, None

        access_key = token_data.get('access_key')
        secret_key = token_data.get('secret_key')
        organization_id = token_data.get('organization_id')
        # Token data uses 'default_project_id' key, not 'project_id'
        project_id = selected_project_id or token_data.get('default_project_id')
        # Region/zone: use stored preference if available, otherwise let CLI use its defaults
        # Scaleway regions: fr-par, nl-ams, pl-waw (each has zones like fr-par-1, nl-ams-1, etc.)
        default_region = token_data.get('default_region')
        default_zone = token_data.get('default_zone')

        if not access_key or not secret_key:
            logger.error("Missing Scaleway access_key or secret_key")
            return False, None, None, None

        # BUILD ISOLATED ENVIRONMENT - NO global os.environ modification!
        # Scaleway CLI uses these environment variables:
        # SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_ORGANIZATION_ID, SCW_DEFAULT_PROJECT_ID
        # SCW_DEFAULT_REGION, SCW_DEFAULT_ZONE
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "SCW_ACCESS_KEY": access_key,
            "SCW_SECRET_KEY": secret_key,
        }
        
        # Add organization ID if available
        if organization_id:
            isolated_env["SCW_DEFAULT_ORGANIZATION_ID"] = organization_id
        
        # Add default project if available
        if project_id:
            isolated_env["SCW_DEFAULT_PROJECT_ID"] = project_id
        
        # Add region/zone if configured (otherwise CLI uses its own defaults)
        if default_region:
            isolated_env["SCW_DEFAULT_REGION"] = default_region
        if default_zone:
            isolated_env["SCW_DEFAULT_ZONE"] = default_zone

        logger.info(f"Scaleway isolated environment configured (region: {default_region or 'CLI default'})")
        logger.info(f"TIME: setup_scaleway_environment_isolated completed in {time.perf_counter() - fn_start:.2f}s")

        return True, project_id, "api_key", isolated_env

    except Exception as e:
        logger.error(f"Failed to setup Scaleway environment: {e}")
        return False, None, None, None


def setup_tailscale_environment_isolated(user_id: str, selected_tailnet: str | None = None):
    """Set up Tailscale environment with isolated credentials - NO global state modification.

    Unlike other providers, Tailscale uses REST API instead of CLI.
    Returns the access token and tailnet for API calls.
    """
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated Tailscale environment...")

        # Get Tailscale token data from database
        stored_data = get_user_token_data(user_id, 'tailscale')

        if not stored_data:
            logger.error("No Tailscale credentials found for user")
            return False, None, None, None

        # Extract credentials from stored data
        client_id = stored_data.get('client_id')
        client_secret = stored_data.get('client_secret')
        nested_token_data = stored_data.get('token_data', {})
        tailnet = selected_tailnet or stored_data.get('tailnet') or '-'
        tailnet_name = stored_data.get('tailnet_name', tailnet)

        if not client_id or not client_secret:
            logger.error("Missing Tailscale client credentials")
            return False, None, None, None

        # Get valid access token (handles refresh if needed)
        from connectors.tailscale_connector.auth import get_valid_access_token
        success, access_token, error = get_valid_access_token(
            client_id, client_secret, nested_token_data
        )

        if not success or not access_token:
            logger.error(f"Failed to get valid Tailscale access token: {error}")
            return False, None, None, None

        # For Tailscale, we don't use environment variables for CLI
        # Instead, we return the token for direct API usage
        # The isolated_env here is used to pass token info to the command executor
        isolated_env = {
            "TAILSCALE_ACCESS_TOKEN": access_token,
            "TAILSCALE_TAILNET": tailnet,
            "TAILSCALE_TAILNET_NAME": tailnet_name,
        }

        logger.info(f"Tailscale isolated environment configured (tailnet: {tailnet_name})")
        logger.info(f"TIME: setup_tailscale_environment_isolated completed in {time.perf_counter() - fn_start:.2f}s")

        return True, tailnet, "oauth", isolated_env

    except Exception as e:
        logger.error(f"Failed to setup Tailscale environment: {e}")
        return False, None, None, None


def execute_tailscale_command(command: str, isolated_env: dict) -> dict:
    """Execute a Tailscale command by translating it to REST API calls.

    Tailscale doesn't have a CLI in the same sense as other providers.
    This function translates text commands to TailscaleClient API calls.

    Supported commands:
    - device list / devices
    - device get <device_id>
    - device authorize <device_id>
    - device delete <device_id>
    - device tags <device_id> <tag1> <tag2> ...
    - auth-key list / keys
    - auth-key create [--reusable] [--ephemeral] [--tags tag1,tag2]
    - auth-key delete <key_id>
    - acl get / acl show
    - dns nameservers
    - dns searchpaths
    - dns preferences
    - routes list / routes
    - status
    """
    from connectors.tailscale_connector.api_client import TailscaleClient

    access_token = isolated_env.get("TAILSCALE_ACCESS_TOKEN")
    tailnet = isolated_env.get("TAILSCALE_TAILNET", "-")

    if not access_token:
        return {
            "success": False,
            "error": "No Tailscale access token available",
            "return_code": 1
        }

    client = TailscaleClient(access_token)

    # Parse the command
    # Remove 'tailscale' prefix if present
    cmd = command.strip()
    if cmd.lower().startswith('tailscale '):
        cmd = cmd[10:].strip()

    parts = cmd.split()
    if not parts:
        return {
            "success": False,
            "error": "Empty command",
            "return_code": 1
        }

    action = parts[0].lower()
    args = parts[1:] if len(parts) > 1 else []

    try:
        # Device commands
        if action in ['device', 'devices']:
            if not args or args[0].lower() == 'list':
                success, devices, error = client.list_devices(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(devices, indent=2),
                        "chat_output": json.dumps(devices, indent=2),
                        "return_code": 0,
                        "device_count": len(devices)
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'get' and len(args) > 1:
                device_id = args[1]
                success, device, error = client.get_device(device_id)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(device, indent=2),
                        "chat_output": json.dumps(device, indent=2),
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'authorize' and len(args) > 1:
                device_id = args[1]
                success, error = client.authorize_device(device_id)
                if success:
                    return {
                        "success": True,
                        "output": f"Device {device_id} authorized successfully",
                        "chat_output": f"Device {device_id} authorized successfully",
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'delete' and len(args) > 1:
                device_id = args[1]
                success, error = client.delete_device(device_id)
                if success:
                    return {
                        "success": True,
                        "output": f"Device {device_id} deleted successfully",
                        "chat_output": f"Device {device_id} deleted successfully",
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'tags' and len(args) > 1:
                device_id = args[1]
                tags = args[2:] if len(args) > 2 else []
                success, error = client.set_device_tags(device_id, tags)
                if success:
                    return {
                        "success": True,
                        "output": f"Tags set on device {device_id}: {tags}",
                        "chat_output": f"Tags set on device {device_id}: {tags}",
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

        # Auth key commands
        elif action in ['auth-key', 'key', 'keys', 'authkey']:
            if not args or args[0].lower() == 'list':
                success, keys, error = client.list_auth_keys(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(keys, indent=2),
                        "chat_output": json.dumps(keys, indent=2),
                        "return_code": 0,
                        "key_count": len(keys)
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'create':
                # Parse optional flags
                reusable = '--reusable' in args
                ephemeral = '--ephemeral' in args
                tags = []
                for i, arg in enumerate(args):
                    if arg == '--tags' and i + 1 < len(args):
                        tags = args[i + 1].split(',')
                        break

                success, key_data, error = client.create_auth_key(
                    tailnet=tailnet,
                    reusable=reusable,
                    ephemeral=ephemeral,
                    tags=tags if tags else None
                )
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(key_data, indent=2),
                        "chat_output": f"Auth key created: {key_data.get('key', 'See output for key')}",
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'delete' and len(args) > 1:
                key_id = args[1]
                success, error = client.delete_auth_key(tailnet, key_id)
                if success:
                    return {
                        "success": True,
                        "output": f"Auth key {key_id} deleted successfully",
                        "chat_output": f"Auth key {key_id} deleted successfully",
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

        # ACL commands
        elif action == 'acl':
            if not args or args[0].lower() in ['get', 'show']:
                success, acl, error = client.get_acl(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(acl, indent=2),
                        "chat_output": json.dumps(acl, indent=2),
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

        # DNS commands
        elif action == 'dns':
            if not args or args[0].lower() == 'nameservers':
                success, dns, error = client.get_dns_nameservers(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(dns, indent=2),
                        "chat_output": json.dumps(dns, indent=2),
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'searchpaths':
                success, paths, error = client.get_dns_searchpaths(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(paths, indent=2),
                        "chat_output": json.dumps(paths, indent=2),
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

            elif args[0].lower() == 'preferences':
                success, prefs, error = client.get_dns_preferences(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(prefs, indent=2),
                        "chat_output": json.dumps(prefs, indent=2),
                        "return_code": 0
                    }
                return {"success": False, "error": error, "return_code": 1}

        # Routes commands
        elif action in ['routes', 'route']:
            if not args or args[0].lower() == 'list':
                success, routes, error = client.get_routes(tailnet)
                if success:
                    return {
                        "success": True,
                        "output": json.dumps(routes, indent=2),
                        "chat_output": json.dumps(routes, indent=2),
                        "return_code": 0,
                        "route_count": len(routes)
                    }
                return {"success": False, "error": error, "return_code": 1}

        # Status command - list devices as a quick status check
        elif action == 'status':
            success, devices, error = client.list_devices(tailnet)
            if success:
                online_count = sum(1 for d in devices if d.get('lastSeen'))
                return {
                    "success": True,
                    "output": json.dumps({
                        "tailnet": tailnet,
                        "device_count": len(devices),
                        "devices": devices
                    }, indent=2),
                    "chat_output": f"Tailnet: {tailnet}\nDevices: {len(devices)} total",
                    "return_code": 0
                }
            return {"success": False, "error": error, "return_code": 1}

        # Settings command
        elif action == 'settings':
            success, settings, error = client.get_tailnet_settings(tailnet)
            if success:
                return {
                    "success": True,
                    "output": json.dumps(settings, indent=2),
                    "chat_output": json.dumps(settings, indent=2),
                    "return_code": 0
                }
            return {"success": False, "error": error, "return_code": 1}

        # Unknown command
        return {
            "success": False,
            "error": f"Unknown Tailscale command: {action}. Supported commands: device list/get/authorize/delete/tags, auth-key list/create/delete, acl get, dns nameservers/searchpaths/preferences, routes list, status, settings",
            "return_code": 1
        }

    except Exception as e:
        logger.error(f"Error executing Tailscale command: {e}")
        return {
            "success": False,
            "error": f"Failed to execute Tailscale command: {str(e)}",
            "return_code": 1
        }


# What the agent is told when no Vercel token is saved. Alerts work without
# one, so this is an expected state, and the investigation carries on.
VERCEL_NO_TOKEN = (
    "No Vercel access token is saved, so Aurora cannot look inside Vercel (logs, deployments, metrics). "
    "Do not retry. Say in the report that Vercel itself could not be checked, and carry on with the alert's "
    "own fields and the other connected tools. An admin can add a token on the Vercel connector page."
)


# An investigation without a saved Railway token sees the Railway skill name its
# tools, which are not offered, and reaches for cloud_exec instead.
_RAILWAY_HAS_NO_CLI = (
    "There is no Railway CLI in Aurora. Railway is read with the railway_* tools, which are"
    " offered only when a saved Railway access token can be read. If they are not in your"
    " tool list, say in the report that Railway itself was not checked because no Railway"
    " access token is saved or it could not be read, and that a member who can edit"
    " connectors can add or check one on the Railway connector page. Do not retry."
)


def _vercel_refusal(command: str) -> Optional[str]:
    """JSON refusal when *command* is not one of the Vercel reads, else None.

    Applies in every mode: Vercel has no read-only token, so the limit on what
    a saved token is used for is this check.
    """
    try:
        reason = vercel_cli_grammar.rejection(shlex.split(command))
    except ValueError:
        reason = "it could not be parsed (check for an unbalanced quote)"
    if not reason:
        return None
    return json.dumps({
        "success": False,
        "error": f"Aurora only reads from Vercel, in every mode. '{command}' was not run: {reason}.",
        "code": "READ_ONLY_CONNECTOR",
        "final_command": command,
        "provider": "vercel",
    })


@contextlib.contextmanager
def _vercel_private_dirs(provider: str, env: Optional[dict]):
    """A home and a working directory no earlier command wrote to, for one Vercel call.

    The CLI takes its API host from a settings file under HOME ("api"), and
    its team and project from files in the working directory, so a file left
    in either would send the token, or the read, somewhere else. Yields the
    working directory to run in, or None for any other provider.
    """
    if provider != 'vercel' or env is None:
        yield None
        return
    if _POD_ISOLATION:
        # The CLI creates its home inside the pod. '/' is not writable there.
        home, cwd, made = f"{_ISOLATED_HOME}/.aurora-vercel-{secrets.token_hex(16)}", "/", None
    else:
        home = cwd = made = tempfile.mkdtemp(prefix="aurora-vercel-")
    env.update(HOME=home, XDG_DATA_HOME=f"{home}/data", XDG_CACHE_HOME=f"{home}/cache")
    try:
        yield cwd
    finally:
        if made:
            shutil.rmtree(made, ignore_errors=True)


def setup_vercel_environment_isolated(user_id: str):
    """Environment for one Vercel CLI call - NO global state modification.

    The CLI reads the token from VERCEL_TOKEN, so the vercel command itself
    never carries it.
    Returns (success, team, auth_method, env); the team is None when none was saved.
    """
    try:
        token_data = get_user_token_data(user_id, 'vercel') or {}
        api_token = token_data.get('api_token')
        if not api_token:
            return False, None, None, None
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            # Replaced for each run by _vercel_private_dirs.
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "VERCEL_TOKEN": api_token,
            "VERCEL_TELEMETRY_DISABLED": "1",
            "NO_COLOR": "1",
        }
        return True, token_data.get('team') or None, "api_token", isolated_env
    except Exception:
        logger.exception("Failed to set up the isolated Vercel environment")
        return False, None, None, None


def setup_flyio_environment_isolated(user_id: str, selected_org: str | None = None):
    """Set up Fly.io environment with isolated credentials - NO global state modification.

    Fly.io CLI (flyctl) uses FLY_API_TOKEN for authentication.
    """
    try:
        fn_start = time.perf_counter()
        logger.info("Setting up isolated Fly.io environment...")

        token_data = get_user_token_data(user_id, 'flyio')

        if not token_data:
            logger.error("No Fly.io credentials found for user")
            return False, None, None, None

        api_token = token_data.get('api_token')
        org_slug = selected_org or token_data.get('org_slug')

        if not api_token:
            logger.error("Missing Fly.io api_token")
            return False, None, None, None

        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": _ISOLATED_HOME,
            "USER": os.environ.get("USER", ""),
            "FLY_API_TOKEN": api_token,
        }

        logger.info("Fly.io isolated environment configured (org: %s)", org_slug)
        logger.info("TIME: setup_flyio_environment_isolated completed in %.2fs", time.perf_counter() - fn_start)

        return True, org_slug, "api_token", isolated_env

    except Exception:
        logger.exception("Failed to setup Fly.io environment")
        return False, None, None, None


# The chat workflow and the RCA task both die at INVESTIGATION_TIMEOUT_SECONDS
# (default 3600). A command that runs until then is killed before a timed-out
# BigQuery job can be cancelled.
_COMMAND_TIMEOUT_CEILING = 600


def get_command_timeout(command: str, user_timeout: int = None) -> int:
    """Use a positive caller timeout. Otherwise pick one from the command."""
    if user_timeout is not None:
        try:
            requested = int(user_timeout)
        except (TypeError, ValueError):
            requested = 0
        # Zero or negative is not a wait, so the command default still applies
        if requested > 0:
            return min(requested, _COMMAND_TIMEOUT_CEILING)

    # Match the bq verb, not the SQL, so "created_at" does not change the limit
    bq_timeout = bq_command_timeout(command)
    if bq_timeout is not None:
        return bq_timeout

    # Oracle Cloud reads only. A listing with --all pages through the tenancy,
    # and the CLI waits between retries when Oracle throttles it.
    if command.lstrip().startswith("oci "):
        return 180

    # Very long-running operations (20 minutes) - based on typical cloud provider timings:
    # - Kubernetes clusters (GKE: 3-6min create/delete, EKS: 10-20min, AKS: 10-18min)
    # - Database instances (Cloud SQL: 5-30min, RDS: 5-45min, Azure SQL: 5-20min)
    # - Database restores (can take 20-45min)
    very_long_ops = [
        "cluster create", "clusters create", "create-cluster", "create cluster",  # K8s cluster creation
        "cluster delete", "clusters delete", "delete-cluster", "delete cluster",  # K8s cluster deletion
        "sql instances create", "instances create",  # GCP Cloud SQL creation
        "sql instances delete", "instances delete",  # GCP Cloud SQL deletion
        "rds create-db-instance", "create-db-instance",  # AWS RDS creation
        "rds delete-db-instance", "delete-db-instance",  # AWS RDS deletion
        "sql db create", "sql server create",  # Azure SQL creation
        "sql db delete", "sql server delete",  # Azure SQL deletion
        "restore"  # Database restores
    ]
    if any(op in command.lower() for op in very_long_ops):
        return 1200

    # Regular long-running operations (5 minutes)
    long_ops = ["delete", "create", "update", "deploy", "apply", "install"]
    if any(word in command for word in long_ops):
        return 300

    # Quick operations (60 seconds)
    return 60


def _cloud_exec_aws_multi_account(
    user_id: str,
    connections: list,
    command: str,
    provider_preference: Optional[str] = None,
    timeout: Optional[int] = None,
    output_file: Optional[str] = None,
    fn_start: float = 0,
    gated_command: Optional[str] = None,
) -> str:
    """Execute an AWS CLI command across all connected accounts and merge results.

    Each account gets its own STS credentials; the command runs in parallel
    via ThreadPoolExecutor.  Results are returned as a JSON object keyed by
    account_id so the agent can reason about per-account output.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    current_mode = get_mode_from_context()
    # Judged with its CLI name, as the single-account path does: `deploy
    # list-deployments` is a CodeDeploy read only as `aws deploy …`.
    judged = _command_for_policy("aws", command)
    allowed, read_only_message = ModeAccessController.ensure_cloud_command_allowed(
        current_mode,
        ask_mode_permits(user_id, judged),
        judged,
        describe_rejection(judged),
    )
    if not allowed:
        logger.warning(read_only_message)
        return json.dumps({
            "success": False,
            "error": read_only_message,
            "code": "READ_ONLY_MODE",
            "multi_account": True,
            "command": command,
            "provider": "aws",
        })

    def _run_on_account(conn: dict) -> dict:
        """Run the command against one account with its own isolated credential env."""
        account_id = conn.get("account_id", "unknown")
        region = conn.get("region") or "us-east-1"
        try:
            success, _region, auth_method, isolated_env = setup_aws_environment_isolated(
                user_id, selected_region=region, target_account_id=account_id
            )
            if not success:
                return {"account_id": account_id, "region": region, "success": False,
                        "error": (
                            "Failed to assume role — check the server log for the "
                            "underlying STS error (ExternalId mismatch and a missing "
                            "trust-policy principal both surface as AccessDenied)"
                        )}

            cmd = command.strip()
            if not cmd.startswith("aws"):
                cmd = f"aws {cmd}"
            if "--region" not in cmd:
                cmd += f" --region {region}"
            if "--output" not in cmd and any(
                kw in cmd for kw in ["list", "describe", "get"]
            ):
                cmd += " --output json"

            effective_timeout = get_command_timeout(cmd, timeout)
            cmd_args = shlex.split(cmd)
            # The gate judged the command once, before the fan-out. The region and
            # output flags added here change its hash, so without the carry every
            # account judges it again. This worker runs in its own copy of the
            # context, so the approval moves for this account only.
            from utils.auth.command_gate import carry_guardrails_approval, release_guardrails_approval
            carried = carry_guardrails_approval(gated_command, cmd_args) if gated_command else None
            try:
                result = terminal_run(
                    cmd_args, capture_output=True, text=True,
                    timeout=effective_timeout, env=isolated_env,
                )
            finally:
                release_guardrails_approval(carried)
            return {
                "account_id": account_id,
                "region": region,
                "success": result.returncode == 0,
                "output": result.stdout.strip() if result.returncode == 0 else result.stderr.strip(),
                "return_code": result.returncode,
            }
        except Exception as e:
            logger.error("Multi-account exec failed for %s: %s", account_id, e)
            return {"account_id": account_id, "region": region, "success": False,
                    "error": str(e)[:300]}

    account_results = {}
    with ThreadPoolExecutor(max_workers=min(len(connections), 10)) as pool:
        # Same context-copy requirement as the Azure fan-out below: without it the
        # guardrail judge sees no user context and fails closed with exit 126.
        futures = {
            pool.submit(contextvars.copy_context().run, _run_on_account, c): c["account_id"]
            for c in connections
        }
        for future in as_completed(futures):
            res = future.result()
            acct = res.pop("account_id")
            account_results[acct] = res

    all_success = all(r.get("success") for r in account_results.values())
    elapsed = time.perf_counter() - fn_start if fn_start else 0
    logger.info("TIME: cloud_exec AWS multi-account (%d accounts) completed in %.2fs",
                len(connections), elapsed)

    return json.dumps({
        "success": all_success,
        "multi_account": True,
        "accounts_queried": len(account_results),
        "command": command,
        "provider": "aws",
        "results_by_account": account_results,
    })


def _is_azure_cli_command(command: str) -> bool:
    """True when the command targets the `az` CLI (not kubectl/helm/terraform)."""
    try:
        first = shlex.split(command)[0].lower() if command.strip() else ''
    except ValueError:
        return False
    return first not in ('kubectl', 'helm', 'terraform')


# Default CLI plus every other binary this tool invokes without prefixing.
# The policy gate and the exec path both read this so they judge the same string.
_PROVIDER_CLIS = {
    "gcp": ("gcloud", ("gcloud", "kubectl", "gsutil", "bq", "helm", "terraform")),
    "gcloud": ("gcloud", ("gcloud", "kubectl", "gsutil", "bq", "helm", "terraform")),
    "aws": ("aws", ("aws", "kubectl", "eksctl", "sam", "cdk", "helm", "terraform")),
    "amazon": ("aws", ("aws", "kubectl", "eksctl", "sam", "cdk", "helm", "terraform")),
    "azure": ("az", ("az", "kubectl", "helm", "terraform")),
    "az": ("az", ("az", "kubectl", "helm", "terraform")),
    "ovh": ("ovhcloud", ("ovhcloud", "kubectl", "helm", "terraform")),
    "scaleway": ("scw", ("scw", "kubectl", "helm", "terraform")),
    "flyio": ("fly", ("fly", "flyctl")),
    "vercel": ("vercel", ("vercel", "vc")),
    "tailscale": ("tailscale", ("tailscale",)),
    "oci": ("oci", ("oci",)),
}


def _first_command_token(command: str) -> str:
    try:
        return shlex.split(command)[0].lower() if command.strip() else ""
    except ValueError:
        return ""


def _command_for_policy(provider: str, command: str) -> str:
    """String the allowlist and the exec path both use.

    `vm list` becomes `az vm list`. Sibling CLIs exec runs bare
    (`kubectl`, `gsutil`, `eksctl`) stay bare so `^kubectl` can match.
    """
    spec = _PROVIDER_CLIS.get((provider or "").lower())
    if spec is None:
        return command
    default_cli, supported = spec
    first = _first_command_token(command)
    # First token is already a CLI this provider runs as-is. A substring
    # check would treat `azcopy` as `az` and skip the prefix exec still adds.
    if first in supported:
        return command
    return f"{default_cli} {command}"


def _azure_can_fan_out(command: str) -> bool:
    """True when a command is safe to run across every subscription at once.

    `aks get-credentials` writes the shared kubeconfig, so running it in parallel
    would race and leave a context from an arbitrary subscription. It must target
    one subscription explicitly. Commands that change the CLI's own state
    (`az login`, `az account clear`, ...) would have every worker rewriting the
    one config dir the fan-out shares, so they take the single-subscription path.
    """
    return (
        _is_azure_cli_command(command)
        and "get-credentials" not in command
        and not azure_login_cache.uses_local_cli_state(command)
    )


def _apply_azure_subscription(command: str, subscription_id: str) -> str:
    """Pin an `az` command to one subscription.

    `az graph query` takes --subscriptions (plural) and is scoped by the caller,
    so it is left alone. The tenant-level `az account` subcommands (`list`,
    `tenant`, `management-group`) reject `--subscription` with "unrecognized
    arguments" (checked against az 2.90.0) and answer the same for every
    subscription, so they are left alone too. Everything else is pinned: `show`
    and `get-access-token` take the flag, and `az account lock` rejects it but
    reads the *active* subscription, so an unpinned copy would report the default
    subscription's locks N times. Pinned, az refuses it loudly instead.
    """
    cmd = command if command.startswith("az ") else f"az {command}"
    words = cmd.split()
    unpinnable_account = (
        len(words) >= 3 and words[1] == "account"
        and words[2] in {"list", "tenant", "management-group"}
    )
    # Already pinned by the caller, or a command that doesn't take --subscription.
    if "--subscription" in cmd or cmd.startswith("az graph") or unpinnable_account:
        return cmd
    return f"{cmd} --subscription {shlex.quote(subscription_id)}"


def _run_azure_on_subscription(conn: dict, command: str, isolated_env: dict, timeout: Optional[int],
                               gated_command: Optional[str] = None) -> dict:
    """Run one subscription-pinned command against the shared, already-authenticated config dir.

    The command is pinned to the subscription, so concurrent workers never contend
    on the CLI's active-subscription state.
    """
    sub_id = conn.get("account_id", "unknown")
    try:
        cmd = _apply_azure_subscription(command.strip(), sub_id)
        try:
            cmd_args = shlex.split(cmd)
        except ValueError as e:
            return {"subscription_id": sub_id, "success": False,
                    "error": f"Command parsing failed: {e}"}
        # The gate judged the command once, before the fan-out. --subscription
        # changes its hash, so without the carry every subscription judges it
        # again. This worker runs in its own copy of the context, so the approval
        # moves for this subscription only.
        from utils.auth.command_gate import carry_guardrails_approval, release_guardrails_approval
        carried = carry_guardrails_approval(gated_command, cmd_args) if gated_command else None
        try:
            result = terminal_run(
                cmd_args,
                capture_output=True, text=True,
                timeout=get_command_timeout(cmd, timeout), env=isolated_env,
            )
        finally:
            release_guardrails_approval(carried)
        return {
            "subscription_id": sub_id,
            "success": result.returncode == 0,
            "output": result.stdout.strip() if result.returncode == 0 else result.stderr.strip(),
            "return_code": result.returncode,
        }
    except Exception as e:
        logger.exception("Multi-subscription exec failed for %s: %s", sub_id, e)
        return {"subscription_id": sub_id, "success": False, "error": str(e)[:300]}


def _fan_out_azure(conns: list, run_one) -> dict:
    """Run run_one(conn) for every connection on a thread pool, keyed by subscription id."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    out = {}
    with ThreadPoolExecutor(max_workers=min(len(conns), 10)) as pool:
        # Worker threads start with an empty context, so user_id/session_id/state/
        # mode are all invisible inside them. That makes the safety guardrail fail
        # closed ("missing user context", exit 126) and makes get_mode_from_context()
        # fall back to "agent". Copy the context per task: a single Context object
        # cannot be entered by two threads at once.
        futures = [pool.submit(contextvars.copy_context().run, run_one, c) for c in conns]
        for future in as_completed(futures):
            res = future.result()
            out[res.pop("subscription_id")] = res
    return out


def _subscriptions_needing_relogin(azure_login, connections: list, results: dict) -> list:
    """Connections whose failure means the cached login itself was unusable."""
    stale = []
    for conn in connections:
        res = results.get(conn.get("account_id", "unknown"), {})
        if not res.get("success") and azure_login.should_relogin(res.get("output", "")):
            stale.append(conn)
    return stale


def _azure_login_ok(azure_login, run_login) -> bool:
    """Log in, or reuse the cached login. An exception counts as a failed login."""
    try:
        if azure_login:
            return azure_login.ensure(run_login)[0]
        return run_login().returncode == 0
    except Exception as e:
        logger.error("Azure authentication error: %s", e)
        return False


def _retry_stale_subscriptions(azure_login, connections: list, results: dict,
                               run_login, run_one, started_at: float) -> None:
    """Log in again once and re-run only the subscriptions a dead cached login failed.

    A relogin that fails or raises leaves the first pass's results as they are.
    """
    stale = _subscriptions_needing_relogin(azure_login, connections, results)
    if not stale:
        return
    try:
        relogin_ok = azure_login.relogin(run_login, started_at)[0]
    except Exception as e:
        logger.error("Azure relogin error: %s", e)
        return
    if relogin_ok:
        logger.info("Cached Azure login was unusable; logged in again, retrying %d subscription(s)", len(stale))
        results.update(_fan_out_azure(stale, run_one))


def _granted_azure_connections(user_id: str, connections: list) -> list:
    """Subscriptions this caller may use. An unlimited connector keeps every row."""
    from utils.auth.connector_access import access_for

    access = access_for(user_id)
    return [
        row for row in connections
        if access.may_use("azure", str(row.get("account_id") or ""))
    ]


def _refuse_resolved_azure(user_id: str, subscription_id, command: str, isolated_env) -> Optional[str]:
    """Deny a subscription login resolved on its own, and drop its temp config."""
    if not user_id or not subscription_id:
        return None
    from utils.auth.connector_access import may_use

    if may_use(user_id, "azure", str(subscription_id)):
        return None
    config_dir = (isolated_env or {}).get("AZURE_CONFIG_DIR")
    if config_dir:
        shutil.rmtree(config_dir, ignore_errors=True)
    return connector_call_denied(user_id, "azure", subscription_id, command)


_AZURE_SUB_PATH = re.compile(r"/subscriptions/([^/\"'\s]+)", re.IGNORECASE)
_AZURE_SUB_FLAGS = {"--subscription", "--subscriptions", "-s"}


def _explicit_azure_subscriptions(command: str) -> Optional[list]:
    """Subscription names or ids the command names. None when it can't be parsed."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    found: list = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        name = token.lower().split("=", 1)[0]
        if name in _AZURE_SUB_FLAGS:
            multi = name == "--subscriptions"
            if "=" in token:
                values = [token.split("=", 1)[1]]
                i += 1
            else:
                values = []
                i += 1
                while i < len(tokens) and not tokens[i].startswith("-"):
                    values.append(tokens[i])
                    i += 1
                    if not multi:
                        break
            if not values:
                found.append("")
            for value in values:
                found.extend(part for part in value.split(",") if part)
            continue
        found.extend(_AZURE_SUB_PATH.findall(token))
        i += 1
    return found


_GCP_PROJECT_FLAGS = {"--project", "--project_id"}


def _explicit_gcp_projects(command: str) -> Optional[list]:
    """Project ids the command names. None when the command can't be parsed."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    found: list = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        name = token.lower().split("=", 1)[0]
        if name not in _GCP_PROJECT_FLAGS:
            i += 1
            continue
        if "=" in token:
            value = token.split("=", 1)[1]
            i += 1
        elif i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            value = tokens[i + 1]
            i += 2
        else:
            # A flag with no value can still hide the project the login would use.
            found.append("")
            i += 1
            continue
        found.append(value)
    return found


def _gcp_granted_scopes(access) -> Optional[list]:
    """Scope ids this role holds, or None when GCP is not limited."""
    if access.credentials("gcp") is None:
        return None
    override = [
        g for g in access.team_rules
        if g.connector == "gcp" and g.team_id in access.team_ids
    ]
    rows = override or [g for g in access.grants if g.connector == "gcp"]
    roles = set(access.roles)
    return [g.scope_id for g in rows if g.role in roles]


def _gcp_denied(
    user_id: str, project: Optional[str], command: str, granted: Optional[list] = None,
) -> str:
    """Refusal for a GCP project. A blank scope still matches any grant, so say no here."""
    denied = connector_call_denied(user_id, "gcp", project or None, command)
    if denied:
        return denied
    # Several grants and no --project. Name them so the next try can pick one.
    if granted:
        listed = ", ".join(str(item) for item in granted)
        return json.dumps({
            "success": False,
            "error": (
                "This command needs one project. Retry with --project set to one of "
                f"these granted projects: {listed}."
            ),
            "code": "CONNECTOR_DENIED",
            "final_command": command,
            "provider": "gcp",
        })
    from utils.auth.connector_access import denial_text
    return json.dumps({
        "success": False,
        "error": denial_text(user_id, "gcp"),
        "code": "CONNECTOR_DENIED",
        "final_command": command,
        "provider": "gcp",
    })


def gcp_login_project(user_id: str, command: str, context_project: Optional[str] = None):
    """Project for the token, and a denial when the command is out of scope.

    A limited role never logs in with an empty scope: that merges every grant
    and mints a token for the root project.
    """
    from utils.auth.connector_access import access_for

    access = access_for(user_id)
    scopes = _gcp_granted_scopes(access)
    named = _explicit_gcp_projects(command)
    # Not limited: keep the previous login, but still honor a project the command names.
    if scopes is None:
        if named:
            return (named[-1] or context_project), None
        return context_project or None, None
    # An unparseable command could hide a project flag.
    if named is None:
        return None, _gcp_denied(user_id, None, command)
    for project in named:
        if not project or not access.may_use("gcp", project):
            return None, _gcp_denied(user_id, project or None, command)
    # gcloud keeps the last --project, so the token has to be for that one.
    if named:
        return named[-1], None
    # A blank scope covers every project, so the root token stays valid.
    if any(scope == "" for scope in scopes):
        return context_project or None, None
    if context_project:
        if access.may_use("gcp", context_project):
            return context_project, None
        return None, _gcp_denied(user_id, context_project, command)
    concrete = [scope for scope in scopes if scope]
    # One granted project is the only place a command with no flag can run.
    if len(concrete) == 1:
        return concrete[0], None
    # More than one grant. An empty scope would mint a token for the root project.
    if len(concrete) > 1:
        return None, _gcp_denied(user_id, None, command, granted=concrete)
    return None, _gcp_denied(user_id, None, command)


def _is_unscoped_azure_graph(command: str) -> bool:
    """True for `az graph`, which is tenant-wide unless a subscription is named."""
    cmd = command.strip()
    if not cmd.startswith("az "):
        cmd = f"az {cmd}"
    return cmd.split()[1:2] == ["graph"]


def _refuse_named_azure(user_id: str, command: str, connections: list) -> Optional[str]:
    """Deny a command that names a subscription this role was not granted.

    Grants are stored by subscription id. A name that doesn't match a connected
    id is refused while the connector is limited, because the login can reach
    any subscription the service principal can see.
    """
    named = _explicit_azure_subscriptions(command)
    from utils.auth.connector_access import access_for

    access = access_for(user_id)
    # Not limited: the command keeps the previous behavior.
    if access.credentials("azure") is None:
        return None
    # An unparseable command could hide a subscription flag.
    if named is None:
        return connector_call_denied(user_id, "azure", None, command)
    # `az graph` with no subscription is tenant-wide, and the pin step leaves it alone.
    if not named and _is_unscoped_azure_graph(command):
        return connector_call_denied(user_id, "azure", None, command)
    by_id = {
        str(row.get("account_id") or "").lower(): str(row.get("account_id") or "")
        for row in connections
        if row.get("account_id")
    }
    for raw in named:
        canonical = by_id.get(str(raw).lower())
        if not canonical or not access.may_use("azure", canonical):
            return connector_call_denied(user_id, "azure", raw or None, command)
    return None


def _cloud_exec_azure_multi_subscription(
    user_id: str,
    connections: list,
    command: str,
    provider_preference: Optional[str] = None,
    timeout: Optional[int] = None,
    output_file: Optional[str] = None,
    fn_start: float = 0,
    gated_command: Optional[str] = None,
) -> str:
    """Execute an Azure CLI command across all connected subscriptions and merge results.

    Every connected subscription belongs to the same service principal (same
    client_id/client_secret/tenant), so one `az login` authenticates all of them
    and the CLI can then be scoped per command with `--subscription`. We therefore
    authenticate ONCE into a single shared AZURE_CONFIG_DIR and fan the (read-only,
    subscription-pinned) commands out across it, instead of paying a full
    `az login` subprocess plus a private temp dir per subscription. That turns the
    cost from 2N subprocesses / N temp dirs into N+1 subprocesses / 1 temp dir.

    Sharing the config dir across threads relies on login happening up front and
    every fanned-out command carrying its own `--subscription` flag rather than
    mutating the CLI's active-subscription setting. When a login for these
    credentials is already cached (utils.cloud.azure_login_cache) the fan-out
    reuses it and spawns no login at all. Results are keyed by subscription id.
    """
    import shutil as _shutil

    current_mode = get_mode_from_context()
    allowed, read_only_message = ModeAccessController.ensure_cloud_command_allowed(
        current_mode, ask_mode_permits(user_id, command), command, describe_rejection(command),
    )
    if not allowed:
        return json.dumps({
            "error": read_only_message,
            "multi_subscription": True,
            "command": command,
            "provider": "azure",
        })

    # Authenticate ONCE for the whole fan-out. subscription_id is left unset: the
    # SP login is tenant-scoped, so the shared session can reach every subscription;
    # each command below pins its own scope with --subscription.
    setup_ok, _sub, _auth, isolated_env, auth_argv = setup_azure_environment_isolated(user_id, None)
    if not setup_ok:
        return json.dumps({
            "success": False,
            "error": _credential_setup_error("Failed to authenticate with Azure"),
            "multi_subscription": True,
            "command": command,
            "provider": "azure",
        })
    # Reuse a cached `az login` for these credentials when there is one, so a warm
    # fan-out spawns no login at all. None means the fan-out keeps its own private
    # directory and logs in once, as before.
    azure_login = azure_login_cache.attach(isolated_env, command)
    config_dir = isolated_env.get("AZURE_CONFIG_DIR")

    def _run_azure_login():
        # Auth and command run as separate argv invocations, never through a shell:
        # the secret would otherwise be exposed to shell metacharacter parsing.
        # auth_argv is already a list, so the secret is never re-lexed.
        return terminal_run(
            auth_argv,
            capture_output=True, text=True, timeout=30,
            env=isolated_env, trusted=True,
        )

    try:
        if not _azure_login_ok(azure_login, _run_azure_login):
            return json.dumps({
                "success": False,
                "error": "Azure authentication failed",
                "multi_subscription": True,
                "command": command,
                "provider": "azure",
            })

        def _run_one(conn: dict) -> dict:
            return _run_azure_on_subscription(conn, command, isolated_env, timeout, gated_command)

        fan_out_started_at = time.time()
        results = _fan_out_azure(connections, _run_one)

        # A cached login can be gone (swept, expired) or predate a newly connected
        # subscription. Log in again once and re-run only the subscriptions it failed.
        if azure_login:
            _retry_stale_subscriptions(azure_login, connections, results,
                                       _run_azure_login, _run_one, fan_out_started_at)
    finally:
        # A private tempdir is removed once every worker is done. A cached login
        # directory is shared and outlives the fan-out; the login cache expires it.
        if config_dir and not azure_login_cache.is_cached_dir(config_dir):
            _shutil.rmtree(config_dir, ignore_errors=True)

    elapsed = time.perf_counter() - fn_start if fn_start else 0
    logger.info("TIME: cloud_exec Azure multi-subscription (%d subs, %s login) completed in %.2fs",
                len(connections), "cached" if azure_login else "single", elapsed)
    return json.dumps({
        "success": all(r.get("success") for r in results.values()),
        "multi_subscription": True,
        "command": command,
        "provider": "azure",
        "results_by_subscription": results,
    })


def cloud_exec(provider: str, command: str, user_id: Optional[str] = None, session_id: Optional[str] = None, provider_preference: Optional[str] = None, timeout: Optional[int] = None, output_file: Optional[str] = None, account_id: Optional[str] = None) -> str:
    """Run arbitrary command against *provider* (gcloud/kubectl/gsutil for GCP, aws/kubectl for AWS).

CLI is very versatile and can be used to do the following things. It should be priority over IaC tools unless it can't be done or better done with IaC.
Here are some examples of what you can do with the CLI:

Compute
 • launch, describe, resize, stop, start, reboot and delete virtual machines or compute instances  
 • manage machine types, images, and auto‑scaling groups  

Storage
 • create, list, upload to, download from, and delete object storage buckets and blobs  
 • attach, snapshot, and manage block‑storage volumes  

Networking
 • create, list, and delete virtual networks, subnets, and routing tables  
 • configure firewalls, security groups, and load balancers  
 • allocate, associate, and release public IP addresses  

Identity & Access
 • create, list, attach, detach, and delete IAM roles, groups, and policies  
 • generate and rotate access keys, service account credentials, and tokens  

Container & Orchestration
 • deploy, list, update, and delete containers and container clusters  
 • manage container registries, push and pull images  

Serverless & Functions
 • deploy, invoke, list, update, and delete serverless functions or functions apps  

Databases & Data Services
 • create, list, scale, backup, restore, and delete managed database instances  
 • execute simple queries or import/export data  

Monitoring & Logging
 • fetch logs, metrics, and health‑check statuses  
 • set up alarms, dashboards, and notifications  

Configuration & Infrastructure as Code
 • apply, plan, and destroy infrastructure templates (e.g., Terraform)  
 • manage configuration parameters and secret stores  

Security & Compliance
 • audit resource configurations, check policy compliance, and remediate issues  
 • scan for vulnerabilities and apply security patches  

    """
    # Import tool capture functions once at the start
    from .cloud_tools import get_tool_capture, get_current_tool_call_id
    
    # Preserve original arguments for signature matching
    # The command will be modified (gcloud prefix, --format, --project flags added)
    # but we need original args to match with LangChain's tool call signature
    original_provider = provider
    original_command = command
    # Bound before the try so the cleanup in finally can always read it, including
    # on paths that return before the provider setup block below.
    isolated_env = None
    
    try:
        fn_start = time.perf_counter()  # Start timing for entire execution
        
        # Get user_id from context if not provided
        if not user_id:
            from utils.cloud.cloud_utils import get_user_context
            context = get_user_context()
            user_id = context.get('user_id') if isinstance(context, dict) else context
            if not user_id:
                return json.dumps({"error": "No user_id provided and no user context found", "final_command": command})
        
        # Get provider preference and selected project/region from context if not provided
        if not provider_preference:
            # First get the user's actual enabled providers from thread-local context
            from utils.cloud.cloud_utils import get_provider_preference
            thread_local_prefs = get_provider_preference()
            
            if thread_local_prefs and len(thread_local_prefs) > 0:
                # Use the user's enabled providers for context detection
                detected_provider = determine_target_provider_from_context(thread_local_prefs)
                logger.info(f"Detected provider from context (from {thread_local_prefs}): {detected_provider}")
                
                if detected_provider:
                    provider_preference = detected_provider
                else:
                    # No provider detected from context, use first enabled provider
                    provider_preference = thread_local_prefs[0]
                    logger.info(f"Using first enabled provider preference: {provider_preference}")
            else:
                return json.dumps({
                    "error": "No cloud provider detected from context. Please specify or connect a provider before running cloud tools.",
                    "requires_connection": True,
                    "success": False,
                    "final_command": command
                })
            selected_project_id = None
        else:
            selected_project_id = None
        logger.info(f"Provider preference: {provider_preference}")

        normalized_provider = _normalize_cloud_exec_provider(provider)
        provider = normalized_provider

        # Unified gate: signature + org policy + LLM judge + HITL (foreground).
        # Provider subcommands arrive without their CLI (`ecs list-clusters`);
        # kubectl/helm/bq already include it and must not be prefixed.
        gated_cmd = _command_for_policy(provider, command)
        if provider == 'vercel':
            # Before the org policy and before the token is loaded.
            refused = _vercel_refusal(gated_cmd)
            if refused:
                logger.warning("cloud_exec refused a Vercel command that is not a read")
                return refused

        if provider == 'railway':
            # Before the org policy, whose refusal would ask for an allow rule
            # that cannot help: there is no Railway CLI to allow.
            return json.dumps({"success": False, "error": _RAILWAY_HAS_NO_CLI, "code": "NO_CLI",
                               "final_command": command, "provider": "railway"})

        # Oracle Cloud is read-only in every mode, so it is judged here, before
        # the guardrail and before any credential is read. No shell reads its
        # commands: these words are executed as they are, minus the options
        # that shape the output. Aurora removes secret values from the result,
        # then applies that shaping and the filters after a pipe in Python.
        oci_argv, oci_output = None, None
        if provider == 'oci':
            # One line from here on: the guardrail's rules and Ask mode's check
            # read a backslash-newline as the end of the command, and would refuse
            # a read written over two lines. original_command stays as written.
            gated_cmd = join_continued_lines(gated_cmd)
            command = gated_cmd
            try:
                oci_argv, oci_output = parse_oci_command(gated_cmd)
            except OciRefused as refused:
                logger.warning("cloud_exec refused an oci command")
                return json.dumps({"success": False, "error": str(refused), "code": "READ_ONLY_CONNECTOR",
                                   "final_command": gated_cmd, "provider": "oci"})
        from utils.auth.command_gate import gate_command
        gate = gate_command(user_id=user_id, tool_name="cloud_exec", command=gated_cmd, shell=False)
        if not gate.allowed:
            logger.warning("cloud_exec blocked for user %s (%s): %s",
                           user_id, gate.code, gate.block_reason[:200])
            error_msg = gate.block_reason
            if gate.code == "POLICY_DENIED" and "No matching allow rule" in error_msg:
                cli = gated_cmd.strip().split(None, 1)[0] if gated_cmd.strip() else provider
                error_msg += (
                    f". To allow {cli} commands, go to Settings > Security > "
                    "Command Policies and re-apply a template or manually add an allow rule."
                )
            return json.dumps({
                "success": False,
                "error": error_msg,
                "code": gate.code,
                "final_command": command,
                "provider": provider.lower(),
            })

        # Guardrail passed. Still refuse before login when this role or team cannot use the connector.
        denied = connector_call_denied(user_id, normalized_provider, account_id, command)
        if denied:
            return denied

        # Set up ISOLATED environment based on provider - NO GLOBAL STATE!
        isolated_env = None
        auth_argv = None
        azure_login = None
        if normalized_provider == 'azure':
            # Azure multi-subscription: fan out only for `az` commands when no
            # specific subscription was requested. kubectl/helm inherit their
            # context from `aks get-credentials` and must not fan out.
            target_subscription = account_id or selected_project_id
            named = _explicit_azure_subscriptions(original_command) if user_id else []
            raw_subs = []
            if user_id:
                from utils.db.connection_utils import get_all_user_connections
                raw_subs = get_all_user_connections(user_id, "azure")
                # --subscription on the command bypasses the account_id check.
                refused_named = _refuse_named_azure(user_id, original_command, raw_subs)
                if refused_named:
                    return refused_named
                # Already scoped, so don't also run it on every other subscription.
                if named and not target_subscription:
                    wanted = str(named[0]).lower()
                    match = next(
                        (row.get("account_id") for row in raw_subs
                         if str(row.get("account_id") or "").lower() == wanted),
                        None,
                    )
                    target_subscription = str(match or "") or None
            if not target_subscription and _azure_can_fan_out(original_command):
                # A grant on one subscription must not log in to the others.
                all_subs = _granted_azure_connections(user_id, raw_subs) if user_id else raw_subs
                if raw_subs and not all_subs:
                    from utils.auth.connector_access import denial_text
                    denied = connector_call_denied(user_id, "azure", None, command)
                    # A whole-connector grant still matches an empty scope, so say no here.
                    return denied or json.dumps({
                        "success": False,
                        "error": denial_text(user_id, "azure"),
                        "code": "CONNECTOR_DENIED",
                        "final_command": command,
                        "provider": "azure",
                    })
                if len(all_subs) > 1:
                    return _cloud_exec_azure_multi_subscription(
                        user_id=user_id,
                        connections=all_subs,
                        command=original_command,
                        provider_preference=provider_preference,
                        timeout=timeout,
                        output_file=output_file,
                        fn_start=fn_start,
                        gated_command=gated_cmd,
                    )
                if len(all_subs) == 1:
                    target_subscription = str(all_subs[0].get("account_id") or "") or None
            if target_subscription and user_id:
                from utils.auth.connector_access import may_use
                if not may_use(user_id, "azure", str(target_subscription)):
                    return connector_call_denied(user_id, "azure", target_subscription, command)
            success, subscription_id, auth_method, isolated_env, auth_argv = setup_azure_environment_isolated(user_id, target_subscription)
            if not success:
                return _credential_setup_failure(f"Failed to setup Azure environment with {provider_preference} authentication", command)
            # The caller named no subscription, so login picked a default. That
            # default still has to be one this role was granted.
            refused = _refuse_resolved_azure(user_id, subscription_id, command, isolated_env)
            if refused:
                return refused
            resource_id = subscription_id
            # Reuse an existing `az login` for these credentials when one is cached.
            # None means this command keeps its private directory and logs in itself.
            azure_login = azure_login_cache.attach(isolated_env, original_command)
        elif normalized_provider == 'aws':
            # AWS multi-account: fan out only if no specific account_id given
            if not account_id:
                from utils.db.connection_utils import get_all_user_aws_connections
                all_conns = get_all_user_aws_connections(user_id) if user_id else []
                if len(all_conns) > 1:
                    return _cloud_exec_aws_multi_account(
                        user_id=user_id,
                        connections=all_conns,
                        command=original_command,
                        provider_preference=provider_preference,
                        timeout=timeout,
                        output_file=output_file,
                        fn_start=fn_start,
                        gated_command=gated_cmd,
                    )
            # Single account path -- either account_id was given or only 1 connection
            success, region, auth_method, isolated_env = setup_aws_environment_isolated(
                user_id,
                selected_region=_get_region_for_account(user_id, account_id) if account_id else selected_project_id,
                target_account_id=account_id,
            )
            if not success:
                return json.dumps({
                    "error": (
                        f"Failed to setup AWS environment with {provider_preference} "
                        "authentication"
                    ),
                    "final_command": command,
                })
            resource_id = region
        elif normalized_provider == 'ovh':
            # OVH isolated setup
            success, project_id, auth_method, isolated_env = setup_ovh_environment_isolated(user_id, selected_project_id)
            if not success:
                return _credential_setup_failure(f"Failed to setup OVH environment with {provider_preference} authentication. Please connect your OVH account first.", command, requires_connection=True)
            resource_id = project_id
        elif normalized_provider == 'scaleway':
            # Scaleway isolated setup
            success, project_id, auth_method, isolated_env = setup_scaleway_environment_isolated(user_id, selected_project_id)
            if not success:
                return _credential_setup_failure(f"Failed to setup Scaleway environment with {provider_preference} authentication. Please connect your Scaleway account first.", command, requires_connection=True)
            resource_id = project_id
        elif normalized_provider == 'oci':
            # Explicit: the bare `else` below is GCP and would run with GCP credentials.
            from utils.auth.token_management import get_token_data
            try:
                isolated_env = build_oci_env(get_token_data(user_id, "oci"), os.environ)
            except OciRefused as refused:
                return _credential_setup_failure(str(refused), command, requires_connection=True)
            # The region the request goes to: the command's own --region, when it names one.
            resource_id, auth_method = oci_output.region or isolated_env["OCI_CLI_REGION"], "api_key"
        elif normalized_provider == 'tailscale':
            # Tailscale isolated setup - uses REST API, not CLI
            success, tailnet, auth_method, isolated_env = setup_tailscale_environment_isolated(user_id, selected_project_id)
            if not success:
                return _credential_setup_failure("Failed to setup Tailscale environment. Please connect your Tailscale account first.", command, requires_connection=True)
            resource_id = tailnet
        elif normalized_provider == 'flyio':
            # Fly.io isolated setup - uses FLY_API_TOKEN env var
            success, org_slug, auth_method, isolated_env = setup_flyio_environment_isolated(user_id, selected_project_id)
            if not success:
                return _credential_setup_failure("Failed to setup Fly.io environment. Please connect your Fly.io account first.", command, requires_connection=True)
            resource_id = org_slug
        elif normalized_provider == 'vercel':
            success, team, auth_method, isolated_env = setup_vercel_environment_isolated(user_id)
            if not success:
                return _credential_setup_failure(VERCEL_NO_TOKEN, command, requires_connection=True)
            resource_id = team
        elif normalized_provider not in CLOUD_EXEC_PROVIDERS:
            return json.dumps({
                "success": False,
                "error": f"Provider '{normalized_provider}' does not support CLI execution through cloud_exec. "
                         f"Supported providers: {', '.join(sorted(CLOUD_EXEC_PROVIDERS))}.",
                "final_command": command,
                "provider": normalized_provider,
            })
        else:
            # GCP isolated setup (default). A grant on project A must not mint
            # a root-project token that can also reach project B.
            from utils.cloud.cloud_utils import get_selected_project_id
            project_for_token, refused_gcp = gcp_login_project(
                user_id, original_command, get_selected_project_id(),
            ) if user_id else (None, None)
            if refused_gcp:
                return refused_gcp
            success, project_id, auth_method, isolated_env = setup_gcp_environment_isolated(
                user_id, project_for_token, provider_preference,
            )
            if not success:
                return _credential_setup_failure(f"Failed to setup GCP environment with {provider_preference} authentication", command)
            resource_id = project_id

        logger.info(f"Using {auth_method} authentication for resource {resource_id}")
        
        # Use the resource_id as region_or_project for command building
        region_or_project = resource_id

        # ------------------------------------------------------------------
        # Resolve human-friendly resource_name for UI (project/subscription/account alias)
        # ------------------------------------------------------------------
        resource_name = None
        try:
            if provider.lower() in ['gcp', 'gcloud']:
                # Fetch friendly project name via Cloud Resource Manager; fallback to project_id
                token = (isolated_env.get("CLOUDSDK_AUTH_ACCESS_TOKEN") 
                         or isolated_env.get("GOOGLE_OAUTH_ACCESS_TOKEN"))
                if token and resource_id:
                    try:
                        r = requests.get(
                            f"https://cloudresourcemanager.googleapis.com/v1/projects/{resource_id}",
                            headers={"Authorization": f"Bearer {token}"},
                            timeout=5
                        )
                        if r.ok:
                            pj = r.json()
                            resource_name = pj.get("name") or pj.get("projectId") or resource_id
                    except Exception:
                        pass  # optional metadata lookup; fallback to resource_id below
                resource_name = resource_name or resource_id

            elif provider.lower() in ['aws', 'amazon']:
                # Prefer account alias from setup; fallback to account ID; append region without parentheses
                label = None
                try:
                    alias = (isolated_env.get("AURORA_AWS_ACCOUNT_ALIAS") or "").strip()
                    if alias:
                        label = alias
                    else:
                        acct_id = (isolated_env.get("AURORA_AWS_ACCOUNT_ID") or "").strip()
                        label = acct_id if acct_id else None
                except Exception:
                    label = None
                resource_name = f"{label} - {region_or_project}" if label else region_or_project

            elif provider.lower() in ['azure', 'az']:
                # Try to resolve subscription display name via ARM
                try:
                    current_mode = get_mode_from_context()
                    az_creds = generate_azure_access_token(user_id, subscription_id=resource_id, mode=current_mode)
                    az_token = az_creds.get("access_token")
                    if az_token and resource_id:
                        sresp = requests.get(
                            f"https://management.azure.com/subscriptions/{resource_id}?api-version=2020-01-01",
                            headers={"Authorization": f"Bearer {az_token}"},
                            timeout=5
                        )
                        if sresp.status_code == 200:
                            sdata = sresp.json()
                            resource_name = sdata.get("displayName") or resource_id
                    if not resource_name:
                        # Some credential stores keep subscription_name alongside id
                        resource_name = az_creds.get("subscription_name", resource_id)
                except Exception:
                    resource_name = resource_id

            elif provider.lower() == 'ovh':
                # Use project ID or endpoint as resource name
                endpoint = isolated_env.get("OVH_ENDPOINT", "ovh-us")
                if resource_id:
                    resource_name = f"OVH {endpoint} - {resource_id}"
                else:
                    resource_name = f"OVH {endpoint}"

            elif provider.lower() == 'scaleway':
                # Use project ID and region as resource name
                region = isolated_env.get("SCW_DEFAULT_REGION", "")
                if resource_id:
                    resource_name = f"Scaleway {region} - {resource_id}" if region else f"Scaleway - {resource_id}"
                else:
                    resource_name = f"Scaleway {region}" if region else "Scaleway"

            elif provider.lower() == 'oci':
                resource_name = f"Oracle Cloud - {resource_id}"

            elif provider.lower() == 'tailscale':
                # Use tailnet name as resource name
                tailnet_name = isolated_env.get("TAILSCALE_TAILNET_NAME")
                if tailnet_name and tailnet_name != "-":
                    resource_name = f"Tailscale - {tailnet_name}"
                elif resource_id and resource_id != "-":
                    resource_name = f"Tailscale - {resource_id}"
                else:
                    resource_name = "Tailscale"
        except Exception:
            resource_name = resource_id
       
        # Special handling for 'gcloud config get-value project'
        # The gcloud CLI ignores environment variables for 'config get-value', which causes confusion
        # because we rely on GOOGLE_CLOUD_PROJECT env var for isolation.
        # We intercept this specific command to return the *effective* project ID.
        if provider.lower() in ['gcp', 'gcloud'] and region_or_project:
             normalized_cmd = command.strip()
             if not normalized_cmd.startswith("gcloud"):
                 normalized_cmd = f"gcloud {normalized_cmd}"
             
             if normalized_cmd == "gcloud config get-value project":
                 logger.info(f"Intercepting 'gcloud config get-value project' to return effective project: {region_or_project}")
                 return json.dumps({
                    "success": True,
                    "command": command,
                    "final_command": command,
                    "region_or_project": region_or_project,
                    "resource_id": resource_id,
                    "auth_method": auth_method,
                    "provider": provider.lower(),
                    "return_code": 0,
                    "chat_output": region_or_project,
                    "output": region_or_project + "\n"
                })

        # Check if this is a resource creation/modification command
        # Commented out to allow all commands
        #if not is_read_only_command(command):
        #    suggestion = suggest_iac_alternative(command)
        #    return json.dumps({
        #        "error": "Resource creation/modification commands are not allowed. Use IaC tools instead.",
        #        "suggestion": suggestion,
        #        "success": False,
        #        "auth_method": auth_method,
        #        "region_or_project": region_or_project
        #    })

        # Special handling for Tailscale - uses REST API instead of CLI
        if provider.lower() == 'tailscale':
            logger.info(f"Executing Tailscale command via REST API: {command}")

            # Check read-only mode
            current_mode = get_mode_from_context()
            if not ask_mode_permits(user_id, command):
                allowed, read_only_message = ModeAccessController.ensure_cloud_command_allowed(
                    current_mode,
                    False,
                    command,
                    describe_rejection(command),
                )
                if not allowed:
                    logger.warning(read_only_message)
                    return json.dumps({
                        "success": False,
                        "error": read_only_message,
                        "code": "READ_ONLY_MODE",
                        "final_command": command,
                        "provider": provider.lower(),
                    })

            # Execute via REST API
            result = execute_tailscale_command(command, isolated_env)

            response = {
                "success": result.get("success", False),
                "command": command,
                "final_command": command,
                "region_or_project": region_or_project,
                "resource_id": resource_id,
                "resource_name": resource_name or "Tailscale",
                "auth_method": auth_method,
                "provider": "tailscale",
                "return_code": result.get("return_code", 1),
                "chat_output": result.get("chat_output", result.get("error", "Command executed")),
            }

            if not result.get("success"):
                response["error"] = result.get("error", "Unknown error")

            if result.get("output"):
                response["output"] = result.get("output")

            logger.info(f"TIME: cloud_exec (tailscale) completed in {time.perf_counter() - fn_start:.2f}s")
            return json.dumps(response)

        # For read-only commands, try to use cloud APIs directly first (disabled for performance)
        # The fast-path below adds significant latency due to per-zone API calls.
        # Temporarily disabled so we always fall back to the CLI, which is faster (~3 s).



        
        # Determine which CLI tool is being invoked based on provider
        import shlex as _shlex  # local alias to avoid clobbering the imported shlex at top
        try:
            _first_token = _shlex.split(command)[0].lower() if command.strip() else ''
        except ValueError:
            _first_token = ''  # fall back gracefully if parsing fails here – will be handled later

        # Same table the policy gate uses, so a sibling CLI is not prefixed
        # on one path and left bare on the other.
        spec = _PROVIDER_CLIS.get(provider.lower())
        if spec is None:
            default_cli, supported_cli_tools = "", ()
        else:
            default_cli, supported_cli_tools = spec

        cli_tool = _first_token if _first_token in supported_cli_tools else default_cli

        # Terraform should run without provider-specific prefixing
        terraform_invocation = cli_tool == 'terraform'

        # Match the string already checked by the allowlist. First-token, not
        # startswith, so `azcopy` is not mistaken for `az`.
        if spec is not None and not terraform_invocation:
            command = _command_for_policy(provider, command)

        # Apply provider-specific convenience flags
        if provider.lower() in ['gcp', 'gcloud'] and cli_tool == 'gcloud':
            # GCP-specific flags - ALWAYS use explicit project (NO global CLI state)
            # BUT skip for 'gcloud config' commands which manage configuration, not resources
            is_config_command = 'gcloud config' in command

            if region_or_project and '--project' not in command and not is_config_command:
                command += f" --project={region_or_project}"
                logger.info(f"Using explicit project: {region_or_project}")
            else:
                # Extract the project from the command if specified
                project_match = re.search(r'--project[=\s]+([^\s]+)', command)
                if project_match:
                    specified_project = project_match.group(1)
                    logger.info(f"Using user-specified project: {specified_project}")

            # Add format json for better parsing if not already specified
            if '--format' not in command and ('list' in command or 'describe' in command):
                command += " --format=json"

            # Add --quiet flag for deletion commands to avoid prompts
            if 'delete' in command and '--quiet' not in command and '-q' not in command:
                command += " --quiet"
                
        elif provider.lower() in ['aws', 'amazon'] and cli_tool == 'aws':
            # AWS-specific flags - ALWAYS use explicit region (NO global CLI state)
            if region_or_project and '--region' not in command:
                command += f" --region {region_or_project}"
                logger.info(f"Using explicit region: {region_or_project}")
            else:
                # Extract the region from the command if specified
                region_match = re.search(r'--region[=\s]+([^\s]+)', command)
                if region_match:
                    specified_region = region_match.group(1)
                    logger.info(f"Using user-specified region: {specified_region}")

            # Add output json for better parsing if not already specified
            if '--output' not in command and ('list' in command or 'describe' in command or 'get' in command):
                command += " --output json"

                
        elif provider.lower() in ['azure', 'az'] and cli_tool == 'az':
            # Pin to the resolved subscription so multi-subscription tenants never
            # rely on whichever subscription the service principal defaults to.
            if region_or_project:
                command = _apply_azure_subscription(command, region_or_project)
            if '--output' not in command and '-o' not in command and ('list' in command or 'show' in command):
                command += " --output=json"

        elif provider.lower() == 'ovh' and cli_tool == 'ovhcloud':
            # OVH-specific flags - add JSON output for better parsing
            # Exclude kubeconfig commands - they need raw YAML output for kubectl
            if '--json' not in command and '-j' not in command and ('list' in command or 'get' in command) and 'kubeconfig' not in command:
                command += " --json"

        elif provider.lower() == 'scaleway' and cli_tool == 'scw':
            # Scaleway-specific flags - add JSON output for better parsing
            # Exclude kubeconfig commands - they need raw YAML output for kubectl
            if '-o' not in command and '--output' not in command and ('list' in command or 'get' in command) and 'kubeconfig' not in command:
                command += " -o json"
                
        elif provider.lower() == 'vercel' and resource_id and not vercel_cli_grammar.has_scope(shlex.split(command)):
            # The saved team, unless the command names one. A token limited to
            # a team answers for nothing else.
            command += f" --scope {shlex.quote(resource_id)}"

        # Ask mode judges the command before Aurora adds the connection's own
        # account below: an account the caller names is refused there.
        requested_command = command

        # --- Auto-inject impersonation flag for gsutil ---------------------------------
        if provider.lower() in ['gcp', 'gcloud'] and cli_tool == 'gsutil' and auth_method == 'impersonated':
            # Read the impersonation email from the per-subprocess isolated_env
            # built by setup_gcp_environment_isolated. os.environ is NOT
            # consulted — this worker is long-lived, and a previous user's
            # terraform call may have left stale CLOUDSDK_*_IMPERSONATE_* vars
            # in os.environ. Using those here would cross-contaminate one
            # user's gsutil command with another user's SA identity.
            sa_email = None
            if isinstance(isolated_env, dict):
                sa_email = (
                    isolated_env.get("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT")
                    or isolated_env.get("CLOUDSDK_IMPERSONATE_SERVICE_ACCOUNT")
                )
            if sa_email and "-i" not in command.split():
                # Prepend the -i flag right after 'gsutil'
                if command.startswith('gsutil'):
                    command = command.replace('gsutil', f'gsutil -i {sa_email}', 1)
                else:
                    # In improbable cases where command starts with e.g. 'sudo gsutil'
                    tokens = command.split()
                    for idx, tok in enumerate(tokens):
                        if tok == 'gsutil':
                            tokens.insert(idx + 1, '-i')
                            tokens.insert(idx + 2, sa_email)
                            command = ' '.join(tokens)
                            break
                logger.info("Injected impersonation flag for gsutil: %s", hash_for_log(sa_email))
                # Add --quiet flag for deletion commands to avoid prompts
                if 'delete' in command and '--quiet' not in command and '-q' not in command:
                    command += " --quiet"

        logger.info(f"Executing command: {command}")

        current_mode = get_mode_from_context()
        allowed, read_only_message = ModeAccessController.ensure_cloud_command_allowed(
            current_mode,
            ask_mode_permits(user_id, requested_command),
            requested_command,
            describe_rejection(requested_command),
        )
        if not allowed:
            logger.warning(read_only_message)
            return json.dumps({
                "success": False,
                "error": read_only_message,
                "code": "READ_ONLY_MODE",
                "final_command": command,
                "provider": provider.lower(),
            })


        # Destructive-command confirmation is handled by the unified command
        # gate earlier in this function (signature + org policy + LLM judge +
        # HITL). Org policy is the source of truth for what requires approval.

        # Check if CLI tool is available before attempting to execute
        if not check_cli_availability(cli_tool):
            logger.error(f"CLI tool '{cli_tool}' is not available")
            return json.dumps({
                "success": False,
                "error": f"CLI tool '{cli_tool}' is not installed or not available in PATH",
                "cli_tool": cli_tool,
                "provider": provider.lower(),
                "command": command,
                "final_command": command,
                "region_or_project": region_or_project,
                "auth_method": auth_method
            })
        
        # Use shlex.split() to properly handle quoted arguments
        try:
            command_args = shlex.split(command)
        except ValueError as e:
            logger.error(f"Failed to parse command: {e}")
            return json.dumps({
                "success": False,
                "error": f"Command parsing failed: {e}",
                "command": command,
                "final_command": command,
                "region_or_project": region_or_project,
                "resource_id": resource_id,
                "resource_name": resource_id,
                "auth_method": auth_method
            })
        
        # Determine adaptive timeout
        effective_timeout = get_command_timeout(command, timeout)
        
        # For Azure, we need to handle authentication differently
        # Execute auth and user command sequentially to preserve argument quoting
        if provider.lower() in ['azure', 'az'] and auth_argv:
            def _run_azure_login():
                return terminal_run(
                    auth_argv,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=isolated_env,
                    trusted=True
                )

            # First, execute the authentication command. With a cached login this
            # only spawns `az login` when the directory is cold.
            try:
                if azure_login:
                    auth_ok, auth_stderr = azure_login.ensure(_run_azure_login)
                else:
                    auth_result = _run_azure_login()
                    auth_ok, auth_stderr = auth_result.returncode == 0, auth_result.stderr
                if not auth_ok:
                    logger.error(f"Azure authentication failed: {auth_stderr}")
                    return json.dumps({
                        "success": False,
                        "error": f"Azure authentication failed: {auth_stderr}",
                        "command": command,
                        "final_command": command
                    })
                logger.info("Azure authentication successful")
            except Exception as auth_error:
                logger.error(f"Azure authentication error: {auth_error}")
                return json.dumps({
                    "success": False,
                    "error": f"Azure authentication error: {str(auth_error)}",
                    "command": command,
                    "final_command": command
                })
            
            # Now execute the user command with preserved arguments
            exec_command = command_args
        else:
            # Use direct command for GCP and AWS
            exec_command = command_args

        bq_token = None
        bq_job_id = None
        bq_location = None
        bq_project = None
        if cli_tool == "bq":
            bq_project = region_or_project
            if isinstance(isolated_env, dict):
                bq_token = (
                    isolated_env.get("CLOUDSDK_AUTH_ACCESS_TOKEN")
                    or isolated_env.get("GOOGLE_OAUTH_ACCESS_TOKEN")
                )
                bq_project = isolated_env.get("GOOGLE_CLOUD_PROJECT") or bq_project
            # Project only. The token is applied inside terminal_run, after the hash.
            prepared = prepare_bq_exec(command, None, bq_project)
            exec_command = prepared.argv
            bq_job_id = prepared.job_id
            bq_location = bq_query_location(prepared.argv)
            # The command's --project_id can differ from the connected project
            bq_project = bq_query_project(prepared.argv, bq_project)

        if oci_argv:
            exec_command = oci_argv  # the words that were judged, without the output options and filters

        # The gate judged gated_cmd; the flags added since then changed the
        # string, so without this terminal_run judges the command again.
        from utils.auth.command_gate import carry_guardrails_approval, release_guardrails_approval
        carried_approval = carry_guardrails_approval(gated_cmd, exec_command)

        # Execute the command
        exec_start = time.perf_counter()
        exec_started_at = time.time()
        try:
            with _vercel_private_dirs(provider.lower(), isolated_env) as run_dir:
                result = terminal_run(
                    exec_command,  # Use chained command for Azure, direct for others
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                    cwd=run_dir,
                    env=isolated_env,  # Use ISOLATED environment - NO global state!
                    # The gate already judged the user command. The token is added
                    # after that hash, and a second judge treats it as theft.
                    trusted=(cli_tool == "bq"),
                    oauth_access_token=bq_token,
                )
            # A cached login can be gone (swept, expired) or predate a newly
            # connected subscription. Log in again and retry exactly once.
            if azure_login and result.returncode != 0 and azure_login.should_relogin(result.stderr):
                logger.info("Cached Azure login was unusable; logging in again and retrying once")
                relogin_ok, _ = azure_login.relogin(_run_azure_login, exec_started_at)
                if relogin_ok:
                    result = terminal_run(
                        exec_command,
                        capture_output=True,
                        text=True,
                        timeout=effective_timeout,
                        env=isolated_env,
                        trusted=(cli_tool == "bq"),
                        oauth_access_token=bq_token,
                    )
            logger.info(f"TIME: cloud command execution took {time.perf_counter() - exec_start:.2f}s")
            if cli_tool == "bq":
                explain_bq_timeout(
                    result,
                    job_id=bq_job_id,
                    project_id=bq_project,
                    location=bq_location,
                    access_token=bq_token,
                    env=isolated_env,
                    timeout_s=effective_timeout,
                )
            # Entra-integrated AKS writes a kubeconfig whose exec plugin defaults to
            # devicecode, which is interactive. Convert it to service-principal auth
            # so subsequent kubectl calls work headless. Non-Entra clusters get a
            # token-based kubeconfig that kubelogin leaves alone, so this is a no-op.
            if (provider.lower() in ('azure', 'az') and result.returncode == 0
                    and 'get-credentials' in command):
                try:
                    conv = terminal_run(
                        ["kubelogin", "convert-kubeconfig", "-l", "azurecli"],
                        capture_output=True, text=True, timeout=30,
                        env=isolated_env, trusted=True,
                    )
                    if conv.returncode != 0:
                        logger.warning("kubelogin convert-kubeconfig failed (rc=%s); kubectl may prompt for devicecode", conv.returncode)
                except FileNotFoundError:
                    logger.warning("kubelogin not found; kubectl against Entra-integrated AKS will fail")
                except Exception as conv_error:
                    logger.warning("kubelogin convert-kubeconfig error: %s", type(conv_error).__name__)
        except FileNotFoundError as e:
            logger.error(f"CLI tool '{cli_tool}' not found: {e}")
            return json.dumps({
                "success": False,
                "error": f"CLI tool '{cli_tool}' not found. This may indicate it's not installed or not in PATH.",
                "cli_tool": cli_tool,
                "provider": provider.lower(),
                "command": command,
                "final_command": command,
                "region_or_project": region_or_project,
                "resource_id": resource_id,
                "resource_name": resource_id,
                "auth_method": auth_method,
                "details": str(e)
            })
        except Exception as e:
            logger.error(f"Unexpected error executing command: {e}")
            return json.dumps({
                "success": False,
                "error": f"Unexpected error executing command: {str(e)}",
                "command": command,
                "final_command": command,
                "region_or_project": region_or_project,
                "resource_id": resource_id,
                "resource_name": resource_id,
                "auth_method": auth_method
            })
        finally:
            # Live through the Azure relogin retry above, gone once the command has run.
            release_guardrails_approval(carried_approval)

        if oci_argv:
            result.returncode, result.stdout, result.stderr = finish_oci_result(
                oci_output, result.returncode, result.stdout, result.stderr)
        
        # Add debug logging for specific commands and failed Scaleway commands.
        # Never for Oracle Cloud: its output can hold what redaction does not
        # recognise, and belongs in the tool result only.
        if not oci_argv and any(keyword in command for keyword in ["compute instances", "ec2 describe-instances", "ecs list-clusters"]):
            logger.info(f"Cloud command executed - Return Code: {result.returncode}")
            logger.info(f"STDOUT: {result.stdout}")
            logger.info(f"STDERR: {result.stderr}")
        
        # Always log Scaleway command failures for debugging
        if provider.lower() == 'scaleway' and result.returncode != 0:
            logger.warning(f"Scaleway command failed - Return Code: {result.returncode}")
            logger.warning(f"Scaleway STDOUT: {result.stdout}")
            logger.warning(f"Scaleway STDERR: {result.stderr}")
        
        serial_port_hint = _extract_serial_port_pagination_hint(result.stderr)
        from .stderr_error_detector import detect_errors_in_stderr
        
        # Check stderr for real errors even if the CLI returned 0
        has_stderr_error, stderr_error_message = detect_errors_in_stderr(result.stderr)
        
        # Determine success based on exit code AND absence of stderr errors
        actual_success = result.returncode == 0 and not has_stderr_error
        
        # Parse the response
        # For successful commands, prefer STDOUT but include benign STDERR messages if STDOUT is empty
        # (Many cloud CLIs write success confirmations to STDERR)
        is_serial_port = "get-serial-port-output" in command
        if actual_success:
            if is_serial_port:
                # Use stdout if it has content, otherwise provide meaningful message
                if result.stdout and result.stdout.strip():
                    chat_output = _sanitize_no_truncate(result.stdout)
                else:
                    # No new output since the --start= position
                    chat_output = "No new serial port output since the specified position."
            else:
                chat_output = result.stdout.strip()
                if not chat_output and result.stderr.strip() and not has_stderr_error:
                    # STDOUT is empty but STDERR has benign messages (e.g., "Deleted [https://...]")
                    chat_output = result.stderr.strip()
                chat_output = sanitize_command_output(chat_output) if chat_output else "Command executed successfully"
            
            # Preserve pagination hint (place at the end so it survives model summarization)
            if serial_port_hint:
                chat_output = f"{chat_output}\n\n[stderr note] {serial_port_hint}"
        else:
            # For failure cases, try to extract meaningful error message
            filtered_stderr = filter_error_messages(result.stderr)
            
            # For OVH, check stdout first as it may contain the actual error JSON
            if provider.lower() == "ovh" and result.stdout and result.stdout.strip():
                try:
                    # OVH API errors may come as JSON in stdout
                    stdout_json = json.loads(result.stdout)
                    if isinstance(stdout_json, dict) and stdout_json.get("message"):
                        chat_output = f"OVH API Error: {stdout_json.get('message')}"
                    else:
                        chat_output = sanitize_command_output(result.stdout)
                except json.JSONDecodeError:
                    chat_output = sanitize_command_output(result.stdout)
            # For Scaleway, combine stdout and stderr for better error visibility
            elif provider.lower() == "scaleway":
                error_parts = []
                if result.stdout and result.stdout.strip():
                    error_parts.append(f"stdout: {result.stdout.strip()}")
                if result.stderr and result.stderr.strip():
                    error_parts.append(f"stderr: {result.stderr.strip()}")
                if error_parts:
                    chat_output = " | ".join(error_parts)
                else:
                    chat_output = f"Scaleway command failed with exit code {result.returncode}"
            else:
                chat_output = sanitize_command_output(filtered_stderr or result.stdout)
            
            # If still empty or just whitespace, provide a fallback message
            if not chat_output or not chat_output.strip():
                if provider.lower() == "ovh":
                    chat_output = f"OVH command failed with exit code {result.returncode}. Check the OVH console for details."
                elif provider.lower() == "scaleway":
                    chat_output = f"Scaleway command failed with exit code {result.returncode}. Check the Scaleway console for details."
                else:
                    chat_output = f"Command failed with exit code {result.returncode}."

        # If output_file is specified, write raw stdout to file (useful for kubeconfig, etc.)
        if output_file and actual_success and result.stdout:
            try:
                output_path = Path(output_file)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(result.stdout)
                logger.info(f"Wrote command output to file: {output_file}")
            except Exception as write_err:
                logger.error(f"Failed to write output to {output_file}: {write_err}")
                # Don't fail the command, just note it in the response
                chat_output = f"{chat_output}\n\nWarning: Failed to write output to {output_file}: {write_err}"

        response = {
            "success": actual_success,
            "command": command,
            "final_command": command,  # Add final_command field
            "region_or_project": region_or_project,

            "resource_id": resource_id,

            "resource_name": resource_name or resource_id,

            "auth_method": auth_method,
            "provider": provider.lower(),
            "return_code": result.returncode,
            "chat_output": chat_output
        }
        
        # Add output_file to response if specified
        if output_file and actual_success:
            response["output_file"] = output_file
        
        # If STDERR contains errors, add them to the response
        if has_stderr_error:
            response["error"] = stderr_error_message
            logger.warning(f"Command had exit code {result.returncode} but STDERR contained errors: {stderr_error_message}")
        
        if actual_success:
            try:
                # Try to parse as JSON if possible
                if result.stdout.strip():
                    output_data = json.loads(result.stdout)
                    
                    # No truncation here - LLM sees full output
                    # Frontend truncation is handled by send_tool_completion() via WebSocket
                    truncated_data = output_data
                    
                    # If it's a large response, summarize it based on provider and command type
                    if isinstance(truncated_data, list) and len(truncated_data) > 0:
                        # Summarize GCP compute instances
                        if "compute instances" in command:
                            summary = []
                            for instance in truncated_data:
                                if isinstance(instance, dict):
                                    summary.append({
                                        "name": instance.get("name"),
                                        "status": instance.get("status"),
                                        "machineType": instance.get("machineType", "").split("/")[-1] if instance.get("machineType") else None,
                                        "zone": instance.get("zone", "").split("/")[-1] if instance.get("zone") else None,
                                        "externalIP": instance.get("networkInterfaces", [{}])[0].get("accessConfigs", [{}])[0].get("natIP") if instance.get("networkInterfaces") else None,
                                        "internalIP": instance.get("networkInterfaces", [{}])[0].get("networkIP") if instance.get("networkInterfaces") else None
                                    })
                            response["data"] = {
                                "resources": summary,
                                "total_count": len(summary),
                                "summary": f"Found {len(summary)} compute instances"
                            }
                        # Summarize AWS EC2 instances
                        elif "ec2 describe-instances" in command and "Reservations" in truncated_data:
                            summary = []
                            for reservation in truncated_data.get("Reservations", []):
                                for instance in reservation.get("Instances", []):
                                    public_ip = instance.get("PublicIpAddress")
                                    private_ip = instance.get("PrivateIpAddress")
                                    summary.append({
                                        "instanceId": instance.get("InstanceId"),
                                        "state": instance.get("State", {}).get("Name"),
                                        "instanceType": instance.get("InstanceType"),
                                        "availabilityZone": instance.get("Placement", {}).get("AvailabilityZone"),
                                        "publicIP": public_ip,
                                        "privateIP": private_ip,
                                        "keyName": instance.get("KeyName"),
                                        "launchTime": instance.get("LaunchTime")
                                    })
                            response["data"] = {
                                "resources": summary,
                                "total_count": len(summary),
                                "summary": f"Found {len(summary)} EC2 instances"
                            }
                        # Summarize AWS ECS clusters
                        elif "ecs list-clusters" in command and "clusterArns" in truncated_data:
                            clusters = truncated_data.get("clusterArns", [])
                            summary = [{"clusterArn": arn, "clusterName": arn.split("/")[-1]} for arn in clusters]
                            response["data"] = {
                                "resources": summary,
                                "total_count": len(summary),
                                "summary": f"Found {len(summary)} ECS clusters"
                            }
                        # Summarize AWS EKS clusters
                        elif "eks list-clusters" in command and "clusters" in truncated_data:
                            clusters = truncated_data.get("clusters", [])
                            summary = [{"clusterName": name} for name in clusters]
                            response["data"] = {
                                "resources": summary,
                                "total_count": len(summary),
                                "summary": f"Found {len(summary)} EKS clusters"
                            }
                        # Summarize OVH flavors (VM types) - these can be 100+ items
                        elif provider.lower() == "ovh" and ("list-flavors" in command or "reference list-flavors" in command):
                            summary = []
                            cheapest_flavors = []  # Track cheapest for chat_output
                            for flavor in truncated_data:
                                if isinstance(flavor, dict):
                                    # Filter to Linux flavors, skip Windows for cleaner output
                                    os_type = flavor.get("osType", "linux")
                                    if os_type == "linux" and flavor.get("available", True):
                                        flavor_entry = {
                                            "id": flavor.get("id"),  # CRITICAL: Include ID for instance creation
                                            "name": flavor.get("name"),
                                            "vcpus": flavor.get("vcpus"),
                                            "ram": flavor.get("ram"),
                                            "disk": flavor.get("disk"),
                                            "type": flavor.get("type"),
                                        }
                                        summary.append(flavor_entry)
                                        # Track cheapest options (s1-2, d2-2, b2-7 are typically cheapest)
                                        name = flavor.get("name", "")
                                        if name in ["s1-2", "d2-2", "b2-7", "b2-15"]:
                                            cheapest_flavors.append(flavor_entry)
                            # Sort by vcpus for easier reading
                            summary.sort(key=lambda x: (x.get("vcpus") or 0, x.get("ram") or 0))
                            response["data"] = {
                                "resources": summary[:10],  # Limit to 10 for LLM
                                "cheapest_options": cheapest_flavors[:4],  # Show cheapest with IDs
                                "total_count": len(truncated_data),
                                "shown_count": min(10, len(summary)),
                                "summary": f"Found {len(truncated_data)} flavors. Use the 'id' field (UUID) for --flavor parameter, NOT the name!"
                            }
                            # Build chat_output with actual IDs for cheapest flavors
                            cheapest_info = []
                            for f in cheapest_flavors[:3]:
                                cheapest_info.append(f"{f.get('name')}: id={f.get('id')}")
                            response["chat_output"] = (
                                f"Found {len(truncated_data)} VM flavors.\n"
                                f"⚠️ IMPORTANT: Use the 'id' field (UUID) for --flavor, NOT the name!\n"
                                f"Cheapest options:\n" + "\n".join(cheapest_info) if cheapest_info else "See data.resources for options"
                            )
                        # Summarize OVH images - these can be 100+ items
                        elif provider.lower() == "ovh" and ("list-images" in command or "reference list-images" in command):
                            summary = []
                            recommended_images = []  # Track recommended for chat_output
                            for image in truncated_data:
                                if isinstance(image, dict):
                                    name = image.get("name", "")
                                    image_id = image.get("id")
                                    # Focus on common Linux distros
                                    if any(distro in name.lower() for distro in ["ubuntu", "debian", "centos", "rocky", "alma"]):
                                        image_entry = {
                                            "id": image_id,  # CRITICAL: Include ID for instance creation
                                            "name": name,
                                        }
                                        summary.append(image_entry)
                                        # Track popular images (Ubuntu 24.04, Debian 12, etc.)
                                        if any(kw in name.lower() for kw in ["ubuntu 24", "ubuntu 22", "debian 12", "rocky 9"]):
                                            recommended_images.append(image_entry)
                            response["data"] = {
                                "resources": summary[:8],  # Limit to 8 for LLM
                                "recommended": recommended_images[:4],  # Show recommended with IDs
                                "total_count": len(truncated_data),
                                "shown_count": min(8, len(summary)),
                                "summary": f"Found {len(truncated_data)} images. Use the 'id' field (UUID) for --boot-from.image, NOT the name!"
                            }
                            # Build chat_output with actual IDs for recommended images
                            recommended_info = []
                            for img in recommended_images[:3]:
                                recommended_info.append(f"{img.get('name')}: id={img.get('id')}")
                            response["chat_output"] = (
                                f"Found {len(truncated_data)} images.\n"
                                f"⚠️ IMPORTANT: Use the 'id' field (UUID) for --boot-from.image, NOT the name!\n"
                                f"Recommended:\n" + "\n".join(recommended_info) if recommended_info else "See data.resources for options"
                            )
                        # Summarize OVH regions
                        elif provider.lower() == "ovh" and "region list" in command:
                            summary = []
                            for region in truncated_data[:20]:
                                if isinstance(region, dict):
                                    summary.append({
                                        "name": region.get("name") or region.get("Name"),
                                        "status": region.get("status") or region.get("Status", "UP"),
                                        "continent": region.get("continentCode") or region.get("ContinentCode"),
                                    })
                                elif isinstance(region, str):
                                    summary.append({"name": region})
                            response["data"] = {
                                "resources": summary,
                                "total_count": len(truncated_data),
                                "summary": f"Found {len(truncated_data)} regions available"
                            }
                            response["chat_output"] = f"Found {len(truncated_data)} OVH regions. Common options: GRA7 (France), SBG5 (France), BHS5 (Canada), US-EAST-VA-1 (US)"
                        # Generic OVH list summarization for other large lists
                        elif provider.lower() == "ovh" and len(truncated_data) > 20:
                            # For any large OVH response, limit to 20 items
                            response["data"] = {
                                "items": truncated_data[:20],
                                "total_count": len(truncated_data),
                                "shown_count": 20,
                                "summary": f"Found {len(truncated_data)} items. Showing first 20."
                            }
                            response["chat_output"] = f"Found {len(truncated_data)} items (showing first 20)"
                        else:
                            # Check if list contains simple values (strings/numbers) vs objects
                            if truncated_data and isinstance(truncated_data[0], (str, int, float, bool)):
                                # Simple values - return as chat_output for plain display
                                response["chat_output"] = json.dumps(truncated_data, indent=2)
                            else:
                                # For other large responses with objects, use the truncated data directly
                                response["data"] = {
                                    "items": truncated_data,
                                    "count": len(truncated_data),
                                    "summary": f"Command executed successfully, returned {len(truncated_data)} items"
                                }
                    else:
                        response["data"] = truncated_data
                else:
                    response["message"] = "Command executed successfully"
                    response["output"] = sanitize_command_output(result.stdout)
            except json.JSONDecodeError:
                # If not JSON, return as text - no truncation here
                # Frontend truncation is handled by send_tool_completion() via WebSocket
                response["output"] = sanitize_command_output(result.stdout)
        else:
            response["error"] = sanitize_command_output(filter_error_messages(result.stderr) or result.stdout)

        if oci_argv and result.returncode != 0 and (result.stderr or result.stdout):
            # The CLI's error is a JSON document, which the line filter above cuts into fragments.
            response["chat_output"] = response["error"] = sanitize_command_output(result.stderr or result.stdout)
            
        # Soft limit: Log warning for large responses but DON'T block - LLM sees full output
        # Frontend truncation is handled by send_tool_completion() via WebSocket
        # Indentation is for a person reading. In an investigation the reader is the
        # model, which pays for the whitespace again on every later turn.
        from chat.backend.agent.rca_switches import TRIMS, investigation_switch
        _indent = None if investigation_switch(TRIMS) else 2
        final_response = json.dumps(response, indent=_indent)
        response_tokens = count_tokens(final_response)
        
        # Proactive sizing threshold (token-based only; no row caps)
        # When responses exceed this, we auto-rerun with a projection preview.
        FILTER_TOKEN_THRESHOLD = 30000

        def _command_already_filtered(cmd: str) -> bool:
            lowered = cmd.lower()
            return any(flag in lowered for flag in ["--filter", "--query", "--limit", "--page-size", "--max-items"])

        def _build_projection_command(provider_name: str, cmd: str) -> Tuple[Optional[str], Optional[str]]:
            lowered = cmd.lower()
            if provider_name.lower() in ['gcp', 'gcloud']:
                if " list" in lowered:
                    base_cmd = re.sub(r'--format[=\s]+[^\s]+', '', cmd).strip()
                    projection = '--format="value(name,status)"'
                    logger.info(f"[cloud_exec] projection builder (gcp list generic): base_cmd={base_cmd}, projection={projection}")
                    return f"{base_cmd} {projection}", "Applied generic projection to reduce list output size"
            elif provider_name.lower() == 'aws':
                # Avoid provider-specific projections for AWS to prevent malformed queries on nested outputs.
                # Let the caller warn and fall back to UI truncation if no safe generic projection exists.
                return None, None
            elif provider_name.lower() in ['azure', 'az']:
                if " list" in lowered and "--query" not in lowered:
                    query = "[].{name:name,id:id,location:location}"
                    logger.info(f"[cloud_exec] projection builder (az list generic): query={query}")
                    return f"{cmd} --query \"{query}\" --output json", "Applied generic projection to reduce list output size"
            return None, None

        try:
            parsed_data = None
            if "data" in response:
                parsed_data = response["data"]
            elif "chat_output" in response:
                # Best-effort parse for arrays to count items
                try:
                    parsed_data = json.loads(response["chat_output"])
                except Exception:
                    parsed_data = None

            logger.info(f"[cloud_exec] sizing check: response_tokens={response_tokens}, threshold={FILTER_TOKEN_THRESHOLD}")
            needs_filter = response_tokens > FILTER_TOKEN_THRESHOLD
            already_filtered = _command_already_filtered(command)
            logger.info(f"[cloud_exec] filter decision: needs_filter={needs_filter}, already_filtered={already_filtered}, command={command}")

            if needs_filter and not already_filtered:
                try:
                    projection_cmd, projection_reason = _build_projection_command(provider, command)
                except Exception as build_err:
                    logger.warning(f"[cloud_exec] projection builder error: {build_err}")
                    projection_cmd, projection_reason = None, None

                logger.info(f"[cloud_exec] projection candidate: {projection_cmd} (reason={projection_reason})")

                if projection_cmd:
                    logger.warning(f"Large response ({response_tokens} tokens) for command: {command[:100]}... retrying with projection preview.")
                    try:
                        filtered_result = terminal_run(
                            shlex.split(projection_cmd),
                            capture_output=True,
                            text=True,
                            timeout=effective_timeout,
                            env=isolated_env,
                            trusted=True
                        )
                        if filtered_result.returncode == 0:
                            filtered_output = filtered_result.stdout.strip() or filtered_result.stderr
                            filtered_output = sanitize_command_output(filtered_output)
                            response["filter_applied"] = True
                            response["filter_command"] = projection_cmd
                            response["filter_reason"] = projection_reason
                            response["original_command"] = command
                            response["original_chat_output"] = response.get("chat_output")
                            response["original_reference"] = "Full result available; rerun without projection or with a different filter if needed."
                            try:
                                filtered_data = json.loads(filtered_result.stdout)
                                filtered_data = truncate_json_fields(filtered_data, max_field_length=10000)
                                response["preview_data"] = filtered_data
                            except Exception:
                                response["preview_data"] = filtered_output
                            # Surface the projected output to UI while keeping original for reference
                            response["chat_output"] = filtered_output if isinstance(filtered_output, str) else str(filtered_output)
                            response["data"] = response.get("preview_data")
                            response["final_command"] = projection_cmd
                            final_response = json.dumps(response, indent=_indent)
                            response_tokens = count_tokens(final_response)
                        else:
                            logger.warning(f"Projection retry command failed (code {filtered_result.returncode}); returning original output.")
                    except Exception as retry_error:
                        logger.warning(f"Projection retry command errored: {retry_error}; returning original output.")
                else:
                    if projection_cmd:
                        response["filter_suggestion"] = {
                            "suggested_command": projection_cmd,
                            "reason": projection_reason
                        }
                    final_response = json.dumps(response, indent=_indent)
                    response_tokens = count_tokens(final_response)

            # If still large or filtering unavailable, attach guidance note
            if response_tokens > FILTER_TOKEN_THRESHOLD:
                response["large_output_note"] = (
                    f"Response is large ({response_tokens} tokens). "
                    "UI may truncate to ~10KB per field. Apply provider projections (e.g., --format/--query) to reduce payload size without limiting rows."
                )
                final_response = json.dumps(response, indent=_indent)
        except Exception as sizing_error:
            logger.debug(f"Output sizing/ filtering check failed: {sizing_error}")
            
        logger.info(f"TIME: cloud_exec completed in {time.perf_counter() - fn_start:.2f}s")
        
        # Capture the successful completion result in the tool capture system
        tool_capture = get_tool_capture()
        # Pass tool_name and tool_kwargs to match the correct parallel call by signature
        # CRITICAL: Use ORIGINAL arguments, not modified command
        current_tool_call_id = get_current_tool_call_id(
            tool_name="cloud_exec",
            tool_kwargs={'provider': original_provider, 'command': original_command}
        )
        
        # Capture the successful result if we have a tool capture and current tool call ID
        if tool_capture and current_tool_call_id:
            logger.info(f"Capturing successful completion result for tool call {current_tool_call_id}")
            tool_capture.capture_tool_end(current_tool_call_id, final_response, is_error=False)
        
        return final_response
        
    except subprocess.TimeoutExpired:
        # Capture the timeout result in the tool capture system
        tool_capture = get_tool_capture()
        current_tool_call_id = get_current_tool_call_id(
            tool_name="cloud_exec",
            tool_kwargs={'provider': original_provider, 'command': original_command}
        )
        
        timeout_result = json.dumps({
            "error": "Command timed out after 30 seconds",
            "success": False,
            "command": command,
            "final_command": command, # Also add here for consistency
            "region_or_project": region_or_project,
            "resource_id": resource_id,
            "resource_name": resource_id,
            "auth_method": auth_method
        })
        
        # Capture the timeout result if we have a tool capture and current tool call ID
        if tool_capture and current_tool_call_id:
            logger.info(f"Capturing timeout result for tool call {current_tool_call_id}")
            tool_capture.capture_tool_end(current_tool_call_id, timeout_result, is_error=True)
        
        return timeout_result
    except Exception as e:
        logger.error(f"Error in cloud_exec: {e}")
        
        # Capture the exception result in the tool capture system
        tool_capture = get_tool_capture()
        current_tool_call_id = get_current_tool_call_id(
            tool_name="cloud_exec",
            tool_kwargs={'provider': original_provider, 'command': original_command}
        )
        
        exception_result = json.dumps({
            "error": f"Cloud execution failed: {str(e)}",
            "success": False,
            "command": command if 'command' in locals() else "unknown",
            "final_command": command if 'command' in locals() else "unknown", # Also add here
            "region_or_project": region_or_project if 'region_or_project' in locals() else "unknown",
            "resource_id": resource_id if 'resource_id' in locals() else "unknown",
            "resource_name": resource_id if 'resource_id' in locals() else "unknown",
            "auth_method": auth_method if 'auth_method' in locals() else "unknown"
        })
        
        # Capture the exception result if we have a tool capture and current tool call ID
        if tool_capture and current_tool_call_id:
            logger.info(f"Capturing exception result for tool call {current_tool_call_id}")
            tool_capture.capture_tool_end(current_tool_call_id, exception_result, is_error=True)
        
        return exception_result
    finally:
        # setup_azure_environment_isolated mkdtemps an AZURE_CONFIG_DIR per call. The
        # fan-out path cleans up after itself, but the single-subscription path
        # returns from ~20 places, so clean up here where every path converges.
        # Without this the dirs accumulate in /tmp for the life of the worker.
        # A cached login directory is shared and outlives the command; the login
        # cache expires those itself.
        if (isinstance(isolated_env, dict) and isolated_env.get("AZURE_CONFIG_DIR")
                and not azure_login_cache.is_cached_dir(isolated_env["AZURE_CONFIG_DIR"])):
            shutil.rmtree(isolated_env["AZURE_CONFIG_DIR"], ignore_errors=True)

cloud_exec_tool = StructuredTool.from_function(cloud_exec) 
