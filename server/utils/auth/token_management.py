"""
Token storage and retrieval for providers (GCP, AWS, Azure).
Manages storing tokens in Vault and database references.
"""

import hashlib
import json
import logging
import secrets
import time
from typing import Dict, Optional, List, Any, NamedTuple
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import safe_provider, hash_for_log

logger = logging.getLogger(__name__)


def _log_no_org(provider: str) -> None:
    logger.warning("[STORE-TOKENS] No org_id resolved, provider %s - token will lack org scope", safe_provider(provider))


def _log_store_start(provider: str) -> None:
    logger.info("[STORE-TOKENS] Starting credential storage for provider: %s", safe_provider(provider))


def _log_store_ok(provider: str, elapsed_ms: float) -> None:
    logger.info("[STORE-TOKENS] Successfully stored credentials for provider %s in %.2fms", safe_provider(provider), elapsed_ms)


def _log_store_fail(provider: str, elapsed_ms: float, exc: Exception) -> None:
    logger.error("[STORE-TOKENS] Failed to store credentials for provider %s after %.2fms: %s: %s", safe_provider(provider), elapsed_ms, type(exc).__name__, exc, exc_info=True)


def store_tokens_in_db(user_id: str, token_data: Dict, provider: str,
                      subscription_name: str = None, subscription_id: str = None,
                      org_id: str = None, schedule_prediscovery: Optional[bool] = None) -> None:
    """
    Store token data in Vault and save secret reference in database.

    Args:
        user_id: User identifier
        token_data: Token data to store
        provider: Provider name (gcp, aws, azure)
        subscription_name: Azure subscription name (optional)
        subscription_id: Azure subscription ID (optional)
        org_id: Organization ID for multi-tenant scoping (optional, auto-resolved from request context)
        schedule_prediscovery: True always schedules prediscovery; user-initiated
            connect routes pass it, since re-connecting with different credentials
            (another project, account or cluster) changes what there is to discover.
            False never schedules it (token refresh). None (default) schedules it
            only when the org had no active row for this provider before the write,
            so refresh and re-save paths that don't opt out stay quiet.
    """
    start_time = time.perf_counter()

    if not org_id:
        try:
            from utils.auth.stateless_auth import resolve_org_id
            org_id = resolve_org_id(user_id)
        except Exception as e:
            logger.debug("Could not resolve org_id: %s", type(e).__name__)

    if not org_id:
        _log_no_org(provider)

    request_org_id = org_id

    try:
        _log_store_start(provider)

        from utils.secrets.secret_ref_utils import SecretRefManager

        secret_manager = SecretRefManager()

        safe_user_id = ''.join(c for c in user_id if c.isalnum() or c in '-_')
        secret_name = f"aurora-dev-{safe_user_id}-{provider}-token"

        token_json = json.dumps(token_data) if isinstance(token_data, dict) else str(token_data)

        try:
            secret_ref = secret_manager.store_secret(secret_name, token_json)
        except Exception as secret_error:
            logger.error("[STORE-TOKENS] Failed to store credentials in Vault: %s: %s", type(secret_error).__name__, secret_error)
            if "not available" in str(secret_error):
                logger.error("[STORE-TOKENS] Please ensure VAULT_ADDR and VAULT_TOKEN environment variables are configured")
            raise
        
        with db_pool.get_admin_connection() as conn:
            cursor = conn.cursor()
            
            resolved_org_id = set_rls_context(cursor, conn, user_id, log_prefix="[STORE-TOKENS]")
            if resolved_org_id:
                request_org_id = resolved_org_id

            # Every write below is an upsert, so token refreshes land here too.
            # Without an explicit choice from the caller, only a provider the org
            # has no active row for counts as a new connector.
            if schedule_prediscovery is None:
                should_schedule = not _has_active_token_row(cursor, request_org_id, provider)
            else:
                should_schedule = schedule_prediscovery

            # Store only metadata and secret reference in database
            if provider == "azure":
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, subscription_id, tenant_id, client_id, client_secret) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "tenant_id = EXCLUDED.tenant_id, "
                    "client_id = EXCLUDED.client_id, "
                    "client_secret = EXCLUDED.client_secret, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, subscription_name, subscription_id, 
                     token_data.get("tenant_id"), token_data.get("client_id"), token_data.get("client_secret"))
                )
            elif provider == "aws":
                # Store external_id separately in Vault if present
                external_id_secret_ref = None
                if token_data.get("external_id"):
                    external_id_secret_name = f"aws-external-id-{user_id}"
                    try:
                        from utils.secrets.secret_ref_utils import SecretRefManager
                        ext_secret_manager = SecretRefManager()
                        external_id_secret_ref = ext_secret_manager.store_secret(
                            external_id_secret_name,
                            token_data["external_id"]
                        )
                        logger.info(f"Stored external_id in Vault: {external_id_secret_ref}")
                    except Exception as e:
                        logger.error(f"Failed to store external_id in Vault: {e}")
                        # Continue without external_id storage - it's optional
                
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, client_secret, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "client_secret = EXCLUDED.client_secret, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, 
                     token_data.get("role_arn"),
                     external_id_secret_ref,
                     None)
                )
            elif provider == "gcp":
                # Extract email from token_data before encryption (if available)
                user_email = token_data.get('email') if isinstance(token_data, dict) else None
                
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, 'N/A', user_email)  # email will be NULL if not present
                )
            elif provider == "grafana":
                # Store Grafana metadata for display (org info + base URL)
                org_name = token_data.get("org_name") if isinstance(token_data, dict) else None
                grafana_org_id = token_data.get("org_id") if isinstance(token_data, dict) else None
                base_url = token_data.get("base_url") if isinstance(token_data, dict) else None
                user_email = token_data.get("user_email") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, subscription_id, client_id, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "client_id = EXCLUDED.client_id, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, org_name, grafana_org_id, base_url, user_email)
                )
            elif provider == "datadog":
                org_name = token_data.get("org_name") if isinstance(token_data, dict) else None
                datadog_org_id = token_data.get("org_id") if isinstance(token_data, dict) else None
                site = token_data.get("site") if isinstance(token_data, dict) else None
                service_account = token_data.get("service_account_name") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, subscription_id, client_id, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "client_id = EXCLUDED.client_id, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, org_name, datadog_org_id, site, service_account)
                )
            elif provider == "netdata":
                space_name = token_data.get("space_name") if isinstance(token_data, dict) else None
                base_url = token_data.get("base_url") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, client_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "client_id = EXCLUDED.client_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, space_name, base_url)
                )
            elif provider == "scaleway":
                # Scaleway: Store access_key as client_id, organization_id as subscription_id
                # Secret key is stored securely in Vault (via secret_ref)
                access_key = token_data.get("access_key") if isinstance(token_data, dict) else None
                organization_id = token_data.get("organization_id") if isinstance(token_data, dict) else None
                project_id = token_data.get("default_project_id") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, subscription_id, subscription_name) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, access_key, organization_id, project_id)
                )
            elif provider == "tailscale":
                # Tailscale: Store OAuth client_id, tailnet as subscription_id, tailnet_name as subscription_name
                # OAuth client_secret and token_data stored in Vault (via secret_ref)
                client_id = token_data.get("client_id") if isinstance(token_data, dict) else None
                tailnet = token_data.get("tailnet") if isinstance(token_data, dict) else None
                tailnet_name = token_data.get("tailnet_name") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, subscription_id, subscription_name) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, client_id, tailnet, tailnet_name)
                )
            elif provider == "cloudflare":
                # Cloudflare: Store email, primary account_id as subscription_id, account_name as subscription_name
                # API token stored in Vault (via secret_ref)
                cf_email = token_data.get("email") if isinstance(token_data, dict) else None
                cf_accounts = token_data.get("accounts", []) if isinstance(token_data, dict) else []
                cf_account_id = cf_accounts[0].get("id") if cf_accounts else None
                cf_account_name = cf_accounts[0].get("name") if cf_accounts else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, email, subscription_id, subscription_name) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "email = EXCLUDED.email, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, cf_email, cf_account_id, cf_account_name)
                )
            elif provider == "splunk":
                # Splunk: Store base_url as client_id, server_name as subscription_name, username as email
                base_url = token_data.get("base_url") if isinstance(token_data, dict) else None
                server_name = token_data.get("server_name") if isinstance(token_data, dict) else None
                username = token_data.get("username") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, subscription_name, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, base_url, server_name, username)
                )
            elif provider == "elastic":
                # Elastic: client_id = Kibana URL for incident deep links (None when the
                # connection has no Kibana — the bare ES REST endpoint is not a usable link),
                # cluster_name as subscription_name, username as email
                kibana_url = token_data.get("kibana_url") if isinstance(token_data, dict) else None
                cluster_name = token_data.get("cluster_name") if isinstance(token_data, dict) else None
                username = token_data.get("username") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, subscription_name, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, kibana_url, cluster_name, username)
                )
            elif provider == "slack":
                # Slack: Store team_id in subscription_id column for efficient workspace lookups
                team_id = token_data.get("team_id") if isinstance(token_data, dict) else None
                
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_id) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, team_id)
                )
            elif provider == "teams":
                tenant_id = token_data.get("tenant_id") if isinstance(token_data, dict) else None
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_id) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, tenant_id),
                )
            elif provider == "google_chat":
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider)
                )
            elif provider == "coroot":
                coroot_url = token_data.get("url") if isinstance(token_data, dict) else None
                coroot_email = token_data.get("email") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, coroot_url, coroot_email)
                )
            elif provider == "bitbucket":
                # Bitbucket: Store workspace slug as subscription_name, workspace UUID as subscription_id,
                # user email as email, auth_type as client_id
                workspace_slug = token_data.get("workspace_slug") if isinstance(token_data, dict) else None
                workspace_uuid = token_data.get("workspace_uuid") if isinstance(token_data, dict) else None
                user_email = token_data.get("email") if isinstance(token_data, dict) else None
                auth_type = token_data.get("auth_type") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, subscription_id, email, client_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "email = EXCLUDED.email, "
                    "client_id = EXCLUDED.client_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, workspace_slug, workspace_uuid, user_email, auth_type)
                )
            elif provider == "thousandeyes":
                # ThousandEyes: Store account_group_id as subscription_id
                account_group_id = token_data.get("account_group_id") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_id) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, account_group_id)
                )
            elif provider == "sharepoint":
                # SharePoint: Store site_id as subscription_id, site_name as subscription_name,
                # user email as email
                site_id = token_data.get("site_id") if isinstance(token_data, dict) else None
                site_name = token_data.get("site_name") if isinstance(token_data, dict) else None
                user_email = token_data.get("user_email") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_id, subscription_name, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, site_id, site_name, user_email)
                )
            elif provider == "bitbucket_workspace_selection":
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider)
                )
            elif provider == "spinnaker":
                # Spinnaker: Store base_url as client_id, auth_type as subscription_name
                base_url = token_data.get("base_url") if isinstance(token_data, dict) else None
                auth_type = token_data.get("auth_type", "token") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, client_id, subscription_name) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "client_id = EXCLUDED.client_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, base_url, auth_type)
                )
            elif provider == "newrelic":
                account_id_val = token_data.get("account_id") if isinstance(token_data, dict) else None
                account_name = token_data.get("account_name") if isinstance(token_data, dict) else None
                region = token_data.get("region") if isinstance(token_data, dict) else None
                user_email = token_data.get("user_email") if isinstance(token_data, dict) else None

                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_id, subscription_name, client_id, email) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "client_id = EXCLUDED.client_id, "
                    "email = EXCLUDED.email, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, account_id_val, account_name, region, user_email)
                )
            elif subscription_name is not None and subscription_id is not None:
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider, subscription_name, subscription_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "subscription_name = EXCLUDED.subscription_name, "
                    "subscription_id = EXCLUDED.subscription_id, "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider, subscription_name, subscription_id)
                )
            else:
                cursor.execute(
                    "INSERT INTO user_tokens (user_id, org_id, secret_ref, provider) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (org_id, provider) DO UPDATE "
                    "SET secret_ref = EXCLUDED.secret_ref, "
                    "org_id = COALESCE(EXCLUDED.org_id, user_tokens.org_id), "
                    "timestamp = CURRENT_TIMESTAMP, "
                    "is_active = TRUE",
                    (user_id, request_org_id, secret_ref, provider)
                )
            
            conn.commit()

        # Clear the secret cache so fresh value is fetched on next retrieval
        try:
            from utils.secrets.secret_cache import clear_secret_cache
            clear_secret_cache(secret_ref)
        except Exception as cache_error:
            logger.warning(f"[STORE-TOKENS] Failed to clear secret cache: {cache_error}")

        # Prediscovery maps the infrastructure a connected provider can see.
        # Refreshing or re-saving an existing connector's credentials changes
        # nothing to discover, and on a busy org it re-ran discovery every hour.
        if should_schedule:
            _schedule_prediscovery(user_id)

        elapsed_time = (time.perf_counter() - start_time) * 1000
        _log_store_ok(provider, elapsed_time)

    except Exception as e:
        elapsed_time = (time.perf_counter() - start_time) * 1000
        _log_store_fail(provider, elapsed_time, e)
        raise


def get_token_data(
    user_id: str, provider: str, org_id: str | None = None, *, raise_on_error: bool = False
) -> Optional[Dict]:
    """
    Retrieve token data from Vault only.

    When org_id is provided, looks up the token by org instead of user
    (connectors are org-shared resources).

    Args:
        user_id: User identifier
        provider: Provider name (gcp, aws, azure) or list of providers
        org_id: Organization ID for multi-tenant lookup (optional)

    Returns:
        Token data dictionary or empty dict if not found
    """
    start_time = time.perf_counter()

    # Resolve org_id from request context if not explicitly provided
    if not org_id:
        try:
            from utils.auth.stateless_auth import resolve_org_id
            org_id = resolve_org_id(user_id)
        except Exception:
            logger.debug("[GET-TOKENS] Could not resolve org_id from request context")

    try:
        logger.debug(
            "[GET-TOKENS] Starting credential retrieval for provider(s): %s, org_id: %s",
            provider,
            org_id,
        )

        # Handle list provider types - get first available provider
        if isinstance(provider, list):
            logger.debug(f"[GET-TOKENS] Searching for credentials across {len(provider)} providers")
            from utils.secrets.secret_ref_utils import get_user_token_data

            for i, p in enumerate(provider):
                logger.debug(f"[GET-TOKENS] Trying provider {i+1}/{len(provider)}: {p}")
                token_data = get_user_token_data(user_id, p, raise_on_error=raise_on_error)
                if token_data:
                    elapsed_time = (time.perf_counter() - start_time) * 1000
                    logger.debug(f"[GET-TOKENS]Found credentials for provider: {p} in {elapsed_time:.2f}ms")
                    return token_data

            elapsed_time = (time.perf_counter() - start_time) * 1000
            logger.debug(f"[GET-TOKENS]️ No credentials found for any provider in list ({elapsed_time:.2f}ms)")
            return {}
        else:
            # Use Vault for single providers
            logger.debug(f"[GET-TOKENS] Single provider credential lookup")
            from utils.secrets.secret_ref_utils import get_user_token_data
            token_data = get_user_token_data(user_id, provider, raise_on_error=raise_on_error)

            elapsed_time = (time.perf_counter() - start_time) * 1000
            if token_data:
                logger.debug(f"[GET-TOKENS]Successfully retrieved credentials in {elapsed_time:.2f}ms")
            else:
                logger.debug(f"[GET-TOKENS]️ No credentials found for provider: {provider} ({elapsed_time:.2f}ms)")

            return token_data if token_data else {}

    except Exception as e:
        # A merge into the stored blob has to tell "Vault is down" from "nothing saved".
        if raise_on_error:
            raise
        elapsed_time = (time.perf_counter() - start_time) * 1000
        logger.error("[GET-TOKENS] Failed to fetch credentials for provider(s) %s after %.2fms: %s", provider, elapsed_time, e)
        return {}


def _has_active_token_row(cursor, org_id: Optional[str], provider: str) -> bool:
    """True when the org already has an active credential row for this provider.

    Matches the (org_id, provider) key the upserts conflict on. On a failed
    lookup it returns False, which keeps the old behaviour (schedule
    prediscovery) and rolls back to a savepoint so the upsert can still run.
    """
    try:
        cursor.execute("SAVEPOINT sp_token_row_check")
        cursor.execute(
            "SELECT 1 FROM user_tokens WHERE org_id IS NOT DISTINCT FROM %s "
            "AND provider = %s AND is_active = TRUE LIMIT 1",
            (org_id, provider),
        )
        exists = cursor.fetchone() is not None
        cursor.execute("RELEASE SAVEPOINT sp_token_row_check")
        return exists
    except Exception as e:
        logger.debug("[STORE-TOKENS] Existing-token lookup failed: %s", type(e).__name__)
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT sp_token_row_check")
        except Exception as rollback_error:
            # The SAVEPOINT itself failed, so there is nothing to roll back to.
            logger.debug("[STORE-TOKENS] Savepoint rollback skipped: %s", type(rollback_error).__name__)
        return False


def _schedule_prediscovery(user_id: str) -> None:
    """Schedule prediscovery with 10-minute debounce after new connector setup."""
    try:
        from utils.cache.redis_client import get_redis_client
        redis = get_redis_client()
        if not redis:
            return
        key = f"prediscovery_pending:{user_id}"
        if not redis.set(key, "1", nx=True, ex=600):
            return
        from chat.background.prediscovery_task import run_prediscovery
        run_prediscovery.apply_async(
            kwargs={"user_id": user_id, "trigger": "new_connector"},
            countdown=600,
        )
        logger.info("[STORE-TOKENS] Scheduled prediscovery for user_hash=%s (10min delay)", hash_for_log(user_id))
    except Exception as e:
        logger.debug("[STORE-TOKENS] Could not schedule prediscovery: %s", e)


# --- Per-user MCP credentials -------------------------------------------------
# A per-user (Entra) custom MCP server keeps one credential per (org, user, label)
# in mcp_user_credentials, where user_tokens keeps one per (org, provider) for the
# whole org. The refresh token is in the secrets backend; the row holds its
# reference. Every write and delete of those rows goes through these helpers, and
# every deleted reference goes through utils.secrets.pending_deletions.

_MCP_LOG = "[MCP-CREDENTIALS]"


class McpUserCredential(NamedTuple):
    """One user's link to one per-user MCP server.

    ``link_id`` is new on every sign-in, so a revoked or replaced link never
    matches what was cached for it, or a refresh that was in flight for it.
    """

    link_id: str
    secret_ref: str
    server_url: str
    client_id: str
    status: str


def _mcp_secret_name(org_id: str, user_id: str, label: str) -> str:
    """A name no other write uses: every sign-in and every refresh gets its own.

    So a secret is only ever referenced by the row that was committed with it,
    and one that never got committed can be deleted without touching the link.
    """
    nonce = secrets.token_hex(16)
    digest = hashlib.sha256(f"{org_id}|{user_id}|{label}|{nonce}".encode()).hexdigest()
    return f"aurora-mcp-user-{digest[:40]}"


def _lock_mcp_user_credential(cursor, org_id: str, user_id: str, label: str) -> None:
    """Serialize writers of one (org, user, label), including while no row exists yet."""
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"mcp-user-credential:{org_id}|{user_id}|{label}",),
    )


def _discard_secrets(refs: List[str]) -> None:
    """Queue and delete secrets that no row references, outside any transaction."""
    from utils.secrets.pending_deletions import drain_secret_deletions, queue_secret_deletions

    if not refs:
        return
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            queue_secret_deletions(cursor, refs)
            conn.commit()
    except Exception as exc:
        logger.warning("%s Could not queue %d secret(s) for deletion: %s", _MCP_LOG, len(refs), type(exc).__name__)
    drain_secret_deletions(refs)


def store_mcp_user_credential(
    user_id: str, org_id: str, label: str, refresh_token: str, server_url: str, client_id: str
) -> str:
    """Keep a fresh sign-in as a new link and return its ``link_id``.

    Replaces the user's earlier link to the same server, whose secret is deleted.
    """
    from utils.secrets import get_secrets_backend
    from utils.secrets.pending_deletions import drain_secret_deletions, queue_secret_deletions

    link_id = secrets.token_hex(16)
    ref = get_secrets_backend().store_secret(_mcp_secret_name(org_id, user_id, label), refresh_token)
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_MCP_LOG):
                raise RuntimeError("no org context for the MCP credential")
            # Two first sign-ins would both find no row to replace, and the
            # second would leave the first one's secret with nothing pointing at it.
            _lock_mcp_user_credential(cursor, org_id, user_id, label)
            cursor.execute(
                "SELECT secret_ref FROM mcp_user_credentials "
                "WHERE org_id = %s AND user_id = %s AND label = %s FOR UPDATE",
                (org_id, user_id, label),
            )
            previous = cursor.fetchone()
            cursor.execute(
                "INSERT INTO mcp_user_credentials "
                "(org_id, user_id, label, secret_ref, server_url, client_id, link_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (org_id, user_id, label) DO UPDATE SET "
                "secret_ref = EXCLUDED.secret_ref, server_url = EXCLUDED.server_url, "
                "client_id = EXCLUDED.client_id, link_id = EXCLUDED.link_id, status = 'linked', "
                "created_at = NOW(), updated_at = NOW(), last_used_at = NULL",
                (org_id, user_id, label, ref, server_url, client_id, link_id),
            )
            replaced = queue_secret_deletions(cursor, [previous[0]] if previous else [])
            conn.commit()
    except Exception:
        _discard_secrets([ref])
        raise
    drain_secret_deletions(replaced)
    return link_id


def update_mcp_user_credential(
    user_id: str, org_id: str, label: str, link_id: str, refresh_token: str
) -> bool:
    """Keep a refreshed grant, only while the same link still exists.

    The new token gets a new secret; the link's previous one is deleted once the
    row points at the new one. False, with the new secret deleted again, when the
    link was revoked or replaced while the refresh was in flight: a refresh must
    never restore it. If the write fails, the link keeps its previous secret.
    """
    from utils.secrets import get_secrets_backend
    from utils.secrets.pending_deletions import drain_secret_deletions, queue_secret_deletions

    ref = get_secrets_backend().store_secret(_mcp_secret_name(org_id, user_id, label), refresh_token)
    replaced: List[str] = []
    current = None
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_MCP_LOG):
                raise RuntimeError("no org context for the MCP credential")
            cursor.execute(
                "SELECT secret_ref FROM mcp_user_credentials "
                "WHERE org_id = %s AND user_id = %s AND label = %s AND link_id = %s FOR UPDATE",
                (org_id, user_id, label, link_id),
            )
            current = cursor.fetchone()
            if current is not None:
                cursor.execute(
                    "UPDATE mcp_user_credentials SET secret_ref = %s, status = 'linked', updated_at = NOW() "
                    "WHERE org_id = %s AND user_id = %s AND label = %s AND link_id = %s",
                    (ref, org_id, user_id, label, link_id),
                )
                replaced = queue_secret_deletions(cursor, [current[0]] if current[0] != ref else [])
            conn.commit()
    except Exception:
        # Nothing was committed, so no row references the new secret.
        _discard_secrets([ref])
        raise
    if current is None:
        _discard_secrets([ref])
        return False
    drain_secret_deletions(replaced)
    return True


def get_mcp_user_credential(user_id: str, org_id: str, label: str) -> Optional[McpUserCredential]:
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_MCP_LOG):
            return None
        cursor.execute(
            "SELECT link_id, secret_ref, server_url, client_id, status FROM mcp_user_credentials "
            "WHERE org_id = %s AND user_id = %s AND label = %s",
            (org_id, user_id, label),
        )
        row = cursor.fetchone()
    return McpUserCredential(*row) if row else None


def set_mcp_user_credential_status(
    user_id: str, org_id: str, label: str, link_id: str, status: str
) -> None:
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_MCP_LOG):
            return
        cursor.execute(
            "UPDATE mcp_user_credentials SET status = %s, updated_at = NOW() "
            "WHERE org_id = %s AND user_id = %s AND label = %s AND link_id = %s",
            (status, org_id, user_id, label, link_id),
        )
        conn.commit()


def mark_mcp_user_credential_used(user_id: str, org_id: str, label: str, link_id: str) -> None:
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_MCP_LOG):
            return
        cursor.execute(
            "UPDATE mcp_user_credentials SET last_used_at = NOW() "
            "WHERE org_id = %s AND user_id = %s AND label = %s AND link_id = %s",
            (org_id, user_id, label, link_id),
        )
        conn.commit()


def list_mcp_user_credentials(actor: str, org_id: str) -> List[Dict[str, Any]]:
    """Every member's links in the org, without credentials."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, actor, org_id=org_id, log_prefix=_MCP_LOG):
            return []
        cursor.execute(
            "SELECT c.id, u.email, c.label, c.created_at, c.last_used_at "
            "FROM mcp_user_credentials c JOIN users u ON u.id = c.user_id AND u.org_id = c.org_id "
            "WHERE c.org_id = %s ORDER BY c.label, u.email",
            (org_id,),
        )
        rows = cursor.fetchall()
    return [
        {
            # The row id is the handle to revoke by: the member's user id never
            # leaves the server.
            "id": row_id, "displayName": email, "server": label,
            "linkedAt": linked.isoformat() if linked else None,
            "lastUsedAt": used.isoformat() if used else None,
        }
        for row_id, email, label, linked, used in rows
    ]


def purge_mcp_user_credentials(
    cursor, org_id: str, *, user_id: Optional[str] = None, label: Optional[str] = None,
    link_id: Optional[str] = None,
) -> List[str]:
    """Delete links in the caller's transaction and queue their secrets.

    With neither ``user_id`` nor ``label``, every link in the org; with
    ``link_id``, only that one sign-in's link. The caller
    commits, then passes the returned references to ``drain_secret_deletions``
    (or leaves them to the retry task).
    """
    from utils.secrets.pending_deletions import queue_secret_deletions

    conditions, values = ["org_id = %s"], [org_id]
    if user_id is not None:
        conditions.append("user_id = %s")
        values.append(user_id)
    if label is not None:
        conditions.append("label = %s")
        values.append(label)
    if link_id is not None:
        conditions.append("link_id = %s")
        values.append(link_id)
    cursor.execute(
        f"DELETE FROM mcp_user_credentials WHERE {' AND '.join(conditions)} RETURNING secret_ref",
        tuple(values),
    )
    return queue_secret_deletions(cursor, [row[0] for row in cursor.fetchall()])


def delete_mcp_user_credentials(
    actor: str, org_id: str, *, user_id: Optional[str] = None, label: Optional[str] = None,
    link_id: Optional[str] = None,
) -> int:
    """Delete links and their secrets. Returns how many links were deleted."""
    from utils.secrets.pending_deletions import drain_secret_deletions

    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, actor, org_id=org_id, log_prefix=_MCP_LOG):
            return 0
        refs = purge_mcp_user_credentials(
            cursor, org_id, user_id=user_id, label=label, link_id=link_id
        )
        conn.commit()
    drain_secret_deletions(refs)
    return len(refs)


def delete_mcp_user_credential_by_id(
    actor: str, org_id: str, row_id: int
) -> Optional[tuple[str, str]]:
    """Delete one link by its row id. Returns its (user_id, label), or None."""
    from utils.secrets.pending_deletions import drain_secret_deletions, queue_secret_deletions

    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, actor, org_id=org_id, log_prefix=_MCP_LOG):
            return None
        cursor.execute(
            "DELETE FROM mcp_user_credentials WHERE org_id = %s AND id = %s "
            "RETURNING user_id, label, secret_ref",
            (org_id, row_id),
        )
        row = cursor.fetchone()
        refs = queue_secret_deletions(cursor, [row[2]]) if row else []
        conn.commit()
    drain_secret_deletions(refs)
    return (row[0], row[1]) if row else None
