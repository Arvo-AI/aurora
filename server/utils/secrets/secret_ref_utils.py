"""
Utility functions for handling secret references in the database.

This module provides functions to store and retrieve secrets using HashiCorp
Vault instead of storing actual token data in the database.
"""

import logging
import json
from typing import TYPE_CHECKING, Optional, Dict, Any, Set, Tuple

from utils.db.db_utils import connect_to_db_as_admin
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import safe_provider
from utils.db.org_scope import resolve_org, org_read_predicate
from utils.secrets.secret_cache import (
    get_cached_secret,
    update_secret_cache,
    clear_secret_cache,
)

if TYPE_CHECKING:
    from utils.secrets.base import SecretsBackend

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------

# Providers whose credentials are managed through Vault.
# All other providers fall back to legacy storage (e.g. raw `token_data` column)
# and therefore should **not** trigger Vault look-ups or warnings.
#
# NOTE: keep this list in lowercase for case-insensitive comparison.

SUPPORTED_SECRET_PROVIDERS: Set[str] = {
    "gcp",      # Google Cloud
    "aws",      # Amazon Web Services
    "cloudwatch", # Approved SNS topic for the CloudWatch webhook
    "azure",    # Microsoft Azure
    "github",   # GitHub tokens
    "gitlab",   # GitLab connector tokens
    "grafana",  # Grafana connector tokens
    "datadog",  # Datadog connector tokens
    "netdata",  # Netdata connector tokens
    "pagerduty", # PagerDuty connector tokens
    "opsgenie",  # OpsGenie connector tokens
    "splunk",    # Splunk connector tokens
    "elastic",   # Elastic Cloud connector tokens
    "ovh",      # OVH Cloud
    "scaleway", # Scaleway Cloud
    "tailscale", # Tailscale VPN
    "cloudflare", # Cloudflare (DNS, Workers, WAF, analytics)
    "slack",    # Slack connector tokens
    "teams",    # Microsoft Teams connector tokens
    "confluence", # Confluence connector tokens
    "jira",       # Jira connector tokens
    "sharepoint", # SharePoint connector tokens
    "coroot",   # Coroot connector tokens
    "rabbitmq", # RabbitMQ management API credentials
    "sqlserver", # SQL Server logins, one per database
    "redis",    # Redis logins, one per instance
    "bitbucket", # Bitbucket connector tokens
    "dynatrace", # Dynatrace connector tokens
    "bigpanda", # BigPanda connector tokens
    "thousandeyes", # ThousandEyes connector tokens
    "aurora",   # Aurora-managed SSH keys
    "jenkins",  # Jenkins CI/CD connector tokens
    "cloudbees", # CloudBees CI connector tokens
    "spinnaker", # Spinnaker CD connector tokens
    "newrelic",  # New Relic connector tokens
    "sentry",    # Sentry connector tokens
    "notion",   # Notion (documentation platform)
    "google",   # Google Chat — provider is "google_chat", split('_')[0] matches this
    "incidentio",  # incident.io connector tokens
    "servicenow",  # ServiceNow connector tokens
    "gcpmonitoring",  # Google Cloud Monitoring webhook secret
    "ocimonitoring",  # Oracle Cloud Monitoring webhook secret
    "vercel",    # Vercel webhook signing secret
    "railway",   # Railway webhook secret
    "rootly",    # Rootly webhook signing secret
    "flyio",    # Fly.io connector tokens
    "oci",      # Oracle Cloud Infrastructure API signing key
    "kubeconfig", # Kubernetes kubeconfig uploads
    "mcp",      # Customer-registered MCP servers (list of servers in one blob)
}


def token_secret_name(user_id: str, provider: str, org_id: Optional[str], kind: str = "token") -> str:
    """The Vault name for the secret of a user_tokens row.

    An org's row is one per (org, provider), so its secret is named by those:
    every member who saves it writes the same place, and nothing saved in
    another org can land there. Naming it by the member who saved it let a
    member who moved to another org overwrite the first org's secret by saving
    the same provider there.

    A row with no org is named by its user, under a "user-" name that differs
    from the old "aurora-dev-{user}-{provider}-token": rows saved before still
    point at those, and nothing writes them any more.
    """
    if org_id:
        return f"{org_secret_prefix(org_id)}{_clean_name(provider)}-{kind}"
    return f"aurora-dev-user-{_clean_name(user_id)}-{_clean_name(provider)}-{kind}"


def _clean_name(value: str) -> str:
    return "".join(c for c in value if c.isalnum() or c in "-_")


def org_secret_prefix(org_id: str) -> str:
    """The start of every Vault name token_secret_name gives an org's secrets."""
    return f"aurora-dev-org-{_clean_name(org_id)}-"


def _says_gone(exc: Exception) -> bool:
    """Whether the backend answered that one secret does not exist. Vault's error
    says so only in its type, AWS Secrets Manager's in its code. A wrong mount
    looks the same, so this is reason to read again, not to disconnect."""
    return type(exc).__name__ == "InvalidPath" or any(
        said in str(exc) for said in ("ResourceNotFoundException", "marked for deletion"))


class SecretRefManager:
    """Manager for handling secret references in the database.

    Uses HashiCorp Vault for actual secret storage. The backend is lazily
    initialized on first use.
    """

    def __init__(self) -> None:
        self._backend: Optional["SecretsBackend"] = None

    # ------------------------------------------------------------------
    # Backend access
    # ------------------------------------------------------------------

    @property
    def backend(self) -> "SecretsBackend":
        """Lazily initialize and return the Vault secrets backend."""
        if self._backend is None:
            from utils.secrets import get_secrets_backend
            self._backend = get_secrets_backend()
        return self._backend

    def is_available(self) -> bool:
        """Check if the secrets backend (Vault) is available."""
        return self.backend.is_available()

    # ------------------------------------------------------------------
    # Secret operations (delegated to Vault backend)
    # ------------------------------------------------------------------

    def store_secret(self, secret_name: str, secret_value: str) -> str:
        """Store a secret in Vault and return the reference.

        Re-storing under an existing name yields the same reference, so any
        copy of the previous value in the shared Redis cache must go — otherwise
        every container keeps serving the old value for the cache TTL (e.g. a
        Slack credential blob still carrying a card channel the user just
        removed, so incident cards keep landing in the deactivated channel).
        """
        secret_ref = self.backend.store_secret(
            secret_name=secret_name,
            secret_value=secret_value,
        )
        clear_secret_cache(secret_ref)
        return secret_ref

    def get_secret(self, secret_ref: str) -> str:
        """Retrieve a secret from Vault using a reference."""
        cached_secret = get_cached_secret(secret_ref)
        if cached_secret is not None:
            return cached_secret

        secret_value = self.backend.get_secret(secret_ref)
        update_secret_cache(secret_ref, secret_value)
        return secret_value

    def delete_secret(self, secret_ref: str) -> bool:
        """Delete a secret from Vault using its reference."""
        try:
            self.backend.delete_secret(secret_ref)
            clear_secret_cache(secret_ref)
            return True
        except Exception as e:
            logger.error("Failed to delete secret: %s", e)
            return False

    # ------------------------------------------------------------------
    # Database operations
    # ------------------------------------------------------------------

    def update_user_token_with_secret_ref(self, user_id: str, provider: str, secret_ref: str) -> bool:
        """Update a user's token record to point at a Vault secret reference."""
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:updateToken]")
            cursor.execute(
                f"UPDATE user_tokens SET secret_ref = %s, is_active = TRUE "
                f"WHERE {predicate} AND provider = %s",
                (secret_ref,) + pred_params + (provider,),
            )
            if cursor.rowcount > 0:
                conn.commit()
                logger.info("Updated secret_ref for provider %s", safe_provider(provider))
                return True
            logger.warning("No record found for provider %s", safe_provider(provider))
            return False
        except Exception as e:
            logger.error("Failed to update secret_ref: %s", e)
            if conn:
                conn.rollback()
            return False
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def has_user_credentials(self, user_id: str, provider: str) -> bool:
        """Lightweight check if user (or their org) has credentials stored."""
        provider_base = provider.lower().split('_')[0]
        if provider_base not in SUPPORTED_SECRET_PROVIDERS:
            return False

        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:hasCreds]")
            cursor.execute(
                f"""SELECT 1 FROM user_tokens
                   WHERE {predicate}
                     AND provider = %s
                     AND secret_ref IS NOT NULL
                     AND is_active = TRUE
                   LIMIT 1""",
                (*pred_params, provider.lower()),
            )
            return cursor.fetchone() is not None
        except Exception as e:
            logger.debug("Error checking credentials for provider %s: %s", safe_provider(provider), e)
            return False
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def get_user_token_data(
        self, user_id: str, provider: str, *, raise_on_error: bool = False, fresh: bool = False,
        _again: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Get user token data from Vault. *fresh* skips the cached copy."""
        provider_base = provider.lower().split('_')[0]
        if provider_base not in SUPPORTED_SECRET_PROVIDERS:
            return None

        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        secret_ref = None

        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:getToken]")
            cursor.execute(
                f"""SELECT secret_ref, client_id, client_secret
                   FROM user_tokens
                   WHERE {predicate}
                     AND provider = %s
                     AND secret_ref IS NOT NULL
                     AND is_active = TRUE
                   LIMIT 1""",
                (*pred_params, provider.lower()),
            )

            result = cursor.fetchone()
            if not result:
                logger.debug("No secret reference found for provider %s", safe_provider(provider))
                return None

            secret_ref, role_arn, external_id_secret_ref = result
            secret_value = (self.backend if fresh else self).get_secret(secret_ref)

            try:
                token_data = json.loads(secret_value)

                if provider == "aws":
                    if role_arn:
                        token_data["role_arn"] = role_arn
                    if external_id_secret_ref:
                        try:
                            external_id = (self.backend if fresh else self).get_secret(external_id_secret_ref)
                            if external_id:
                                token_data["external_id"] = external_id
                        except Exception as e:
                            logger.warning("Failed to retrieve AWS external_id: %s", e)

                return token_data

            except json.JSONDecodeError:
                return {"token": secret_value}

        except Exception as e:
            error_msg = str(e) if e else repr(e)
            error_type = type(e).__name__
            logger.error(
                "Failed to get token data for provider %s: %s (%s)",
                provider, error_msg or "Unknown error", error_type,
            )

            error_str = error_msg.lower()
            # A missing secret is "not connected", not a failed read of the others.
            missing = secret_ref and ("not found" in error_str or "no versions" in error_str or "invalidpath" in error_str)
            if not (_again and secret_ref and (missing or _says_gone(e))):
                if not missing:
                    # Callers that merge into the stored blob must not treat this as empty.
                    if raise_on_error:
                        raise
                    return None
                logger.info(
                    "Secret not found in Vault for provider %s. Clearing stale secret_ref.",
                    provider,
                )
                self._clear_secret_ref(user_id, provider, secret_ref)
                return None
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
        # A save writes a new secret and deletes the one it replaced once the
        # row points at the new one, so a read that began before the save can
        # find its secret gone. Read the row again before calling it missing.
        return self.get_user_token_data(user_id, provider, raise_on_error=raise_on_error, fresh=fresh, _again=False)

    def migrate_token_to_secret_ref(self, user_id: str, provider: str) -> bool:
        """Migrate an existing token from token_data column to Vault."""
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:migrate]")

            cursor.execute(
                f"SELECT token_data FROM user_tokens "
                f"WHERE {predicate} AND provider = %s AND secret_ref IS NULL",
                pred_params + (provider,),
            )

            result = cursor.fetchone()
            if not result:
                logger.info("No token data to migrate for provider %s", safe_provider(provider))
                return False

            token_data = result[0]
            secret_name = token_secret_name(user_id, provider, org_id)

            token_json = json.dumps(token_data) if isinstance(token_data, dict) else str(token_data)
            secret_ref = self.store_secret(secret_name, token_json)

            cursor.execute(
                f"UPDATE user_tokens SET secret_ref = %s "
                f"WHERE {predicate} AND provider = %s",
                (secret_ref,) + pred_params + (provider,),
            )

            conn.commit()
            logger.info("Successfully migrated token to Vault for provider %s", safe_provider(provider))
            return True

        except Exception as e:
            logger.error("Failed to migrate token to Vault: %s", e)
            if conn:
                conn.rollback()
            return False
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    # ------------------------------------------------------------------
    # Database helpers
    # ------------------------------------------------------------------

    def _clear_secret_ref(self, user_id: str, provider: str, secret_ref: str) -> None:
        """Disconnect the org's row for provider if it still points at a missing secret.

        A save writes a new secret and deletes the one it replaced, so a reader
        that fetched the old reference just before can find it gone: the row
        then points at the new one and must be left alone.
        """
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:clearRef]")
            cursor.execute(
                f"UPDATE user_tokens SET is_active = FALSE, secret_ref = NULL "
                f"WHERE {predicate} AND provider = %s AND secret_ref = %s",
                (*pred_params, provider, secret_ref),
            )
            conn.commit()
            logger.info(
                "Cleared stale secret_ref for provider %s (secret not found)",
                provider,
            )
        except Exception as e:
            logger.warning("Failed to clear stale secret_ref for provider %s: %s", safe_provider(provider), e)
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def delete_user_secret(self, user_id: str, provider: str) -> Tuple[bool, int]:
        """Delete a provider's credentials from Vault and the database for the whole org.

        Scoping uses the org-read predicate (user_id OR org_id) so any authorized
        org member can disconnect a connector regardless of who originally created it.
        Deleting the shared row removes access for all org members, which is the
        correct outcome — the credential no longer exists for the org.
        """
        org_id = resolve_org(user_id)
        predicate, pred_params = org_read_predicate(user_id, org_id)
        conn = None
        cursor = None
        delete_success = True
        deleted_rows = 0

        try:
            conn = connect_to_db_as_admin()
            cursor = conn.cursor()

            set_rls_context(cursor, conn, user_id, log_prefix="[SecretRef:deleteSecret]")

            cursor.execute(
                f"SELECT secret_ref FROM user_tokens "
                f"WHERE {predicate} AND provider = %s AND secret_ref IS NOT NULL",
                (*pred_params, provider),
            )
            for row in cursor.fetchall():
                if not self.delete_secret(row[0]):
                    logger.warning("Failed to delete secret from Vault for provider %s", safe_provider(provider))
                    delete_success = False

            cursor.execute(
                f"DELETE FROM user_tokens WHERE {predicate} AND provider = %s",
                (*pred_params, provider),
            )
            deleted_rows = cursor.rowcount
            conn.commit()

            if deleted_rows > 0:
                logger.info("Deleted credentials for provider %s", safe_provider(provider))

            return delete_success, deleted_rows

        except Exception as e:
            logger.error("Failed to delete user secret for provider %s: %s", safe_provider(provider), e)
            if conn:
                conn.rollback()
            return False, 0
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()


# Convenience functions for backward compatibility
secret_manager = SecretRefManager()


def has_user_credentials(user_id: str, provider: str) -> bool:
    """Lightweight check if user has credentials stored (without accessing secrets)."""
    return secret_manager.has_user_credentials(user_id, provider)


def get_user_token_data(
    user_id: str, provider: str, *, raise_on_error: bool = False, fresh: bool = False
) -> Optional[Dict[str, Any]]:
    """Get user token data, automatically handling secret references."""
    return secret_manager.get_user_token_data(user_id, provider, raise_on_error=raise_on_error, fresh=fresh)


def get_token_owner_id(user_id: str, provider: str, *, org_id: Optional[str] = None) -> str:
    """Return the user_id of the row that owns the provider token visible to user_id.

    When credentials are shared within an org the stored row belongs to the
    user who originally connected the provider (User A), not the requesting
    user (User B).  Resources derived from that identity — such as GCP service
    account names that embed a hash of the owner's user_id — must be looked up
    using the owner's user_id, not the requester's.

    Falls back to the requesting user_id if no row is found or the lookup fails.

    A caller about to store a secret under the owner's name passes ``org_id``,
    the org its request was authorized for. The lookup then runs in that org
    (the cached one can lag a move between orgs), also finds a row whose secret
    was lost, and a failure raises instead: such a caller must not take
    "unknown" for "nobody".
    """
    provider_base = provider.lower().split('_')[0]
    pinned_org = org_id
    org_id = pinned_org or resolve_org(user_id)
    predicate, pred_params = org_read_predicate(user_id, org_id)
    conn = None
    cursor = None
    try:
        conn = connect_to_db_as_admin()
        cursor = conn.cursor()
        set_rls_context(cursor, conn, user_id, org_id=pinned_org, log_prefix="[SecretRef:tokenOwner]")
        # A writer wants the row's owner even when its secret was lost and the
        # row deactivated: the upsert keeps that owner, so the new secret has to
        # be stored under that owner's name too.
        live_only = "" if pinned_org else "AND secret_ref IS NOT NULL AND is_active = TRUE"
        cursor.execute(
            f"""SELECT user_id FROM user_tokens
               WHERE {predicate}
                 AND provider = %s
                 {live_only}
               ORDER BY (org_id IS NOT NULL) DESC, timestamp DESC
               LIMIT 1""",
            (*pred_params, provider_base),
        )
        row = cursor.fetchone()
        return row[0] if row else user_id
    except Exception as e:
        logger.debug("get_token_owner_id lookup failed for provider %s: %s", safe_provider(provider), e)
        if pinned_org:
            raise
        return user_id
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def migrate_user_token_to_secret_ref(user_id: str, provider: str) -> bool:
    """Migrate a user's token from database storage to Vault."""
    return secret_manager.migrate_token_to_secret_ref(user_id, provider)


def delete_user_secret(user_id: str, provider: str) -> Tuple[bool, int]:
    """Delete a user's secret from Vault and clear its reference from the database."""
    return secret_manager.delete_user_secret(user_id, provider)
