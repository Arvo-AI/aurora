"""Casbin RBAC enforcer singleton with domain (org) support.

Initialises a Casbin enforcer backed by the Aurora PostgreSQL database via
the SQLAlchemy adapter.  The ``casbin_rule`` table is created automatically
on first connection.

Domain-based RBAC: every policy and role assignment is scoped to an org_id
(the "domain" in Casbin terminology).  Wildcard domain "*" policies apply
to all orgs.
"""

import logging
import os
import threading

import casbin
from casbin_sqlalchemy_adapter import Adapter
from sqlalchemy import create_engine

from utils.cache.redis_client import get_redis_client
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_enforcer: casbin.Enforcer | None = None
_lock = threading.RLock()

POLICY_VERSION_KEY = "casbin:policy_version"
_cached_version: str | None = None

# Default permission policies seeded on first run.
# Format: (role, domain, resource, action)
# domain="*" means the policy applies to every org.
_DEFAULT_POLICIES = [
    # --- viewer permissions (read-only) ---
    ("viewer", "*", "incidents", "read"),
    ("viewer", "*", "postmortems", "read"),
    ("viewer", "*", "artifacts", "read"),
    ("viewer", "*", "dashboards", "read"),
    ("viewer", "*", "connectors", "read"),
    ("viewer", "*", "chat", "read"),
    ("viewer", "*", "chat", "write"),
    ("viewer", "*", "memory", "read"),
    ("viewer", "*", "ssh_keys", "read"),
    ("viewer", "*", "vms", "read"),
    ("viewer", "*", "llm_usage", "read"),
    ("viewer", "*", "graph", "read"),
    ("viewer", "*", "user_preferences", "read"),
    ("viewer", "*", "user_preferences", "write"),
    ("viewer", "*", "rca_emails", "read"),
    # A phone number is a person's own: every role adds and removes theirs.
    ("viewer", "*", "rca_phones", "read"),
    ("viewer", "*", "rca_phones", "write"),
    ("viewer", "*", "actions", "read"),
    ("viewer", "*", "detection_checks", "read"),

    # --- editor permissions (mutating operations) ---
    ("editor", "*", "connectors", "write"),
    ("editor", "*", "incidents", "write"),
    ("editor", "*", "postmortems", "write"),
    ("editor", "*", "artifacts", "write"),
    ("editor", "*", "memory", "write"),
    ("editor", "*", "ssh_keys", "write"),
    ("editor", "*", "vms", "write"),
    ("editor", "*", "rca_emails", "write"),
    ("editor", "*", "notification_settings", "write"),
    ("editor", "*", "graph", "write"),
    ("editor", "*", "actions", "write"),
    ("editor", "*", "detection_checks", "write"),

    # --- admin-only permissions ---
    ("admin", "*", "users", "manage"),
    ("admin", "*", "llm_config", "write"),
    ("admin", "*", "llm_config", "read"),
    ("admin", "*", "admin", "access"),
    ("admin", "*", "org", "manage"),
    # Other members' phone numbers: see them, remove them, assign one.
    ("admin", "*", "rca_phones", "manage"),
]

# Role hierarchy: admin > editor > viewer
# With domains, grouping is (parent_role, child_role, domain).
# Using "*" so the hierarchy applies in all orgs.
_DEFAULT_ROLE_HIERARCHY = [
    ("admin", "editor", "*"),
    ("editor", "viewer", "*"),
]


def _build_db_url() -> str:
    """Build a SQLAlchemy-compatible database URL from environment variables."""
    import urllib.parse
    db_name = os.environ["POSTGRES_DB"]
    db_user = os.environ["POSTGRES_USER"]
    db_password = urllib.parse.quote_plus(os.getenv("POSTGRES_PASSWORD", ""))
    db_host = os.environ["POSTGRES_HOST"]
    db_port = os.environ["POSTGRES_PORT"]
    # Name the DBAPI explicitly instead of relying on the bare "postgresql://"
    # default: SQLAlchemy 2.1 changed that default from psycopg2 to psycopg (v3),
    # which we don't install, so a bare URL raises ModuleNotFoundError there and
    # takes the whole Casbin enforcer (and every RBAC-guarded route) down with it.
    url = f"postgresql+psycopg2://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"
    query_params = {}
    pg_sslmode = os.getenv("POSTGRES_SSLMODE", "prefer")
    if pg_sslmode:
        query_params["sslmode"] = pg_sslmode
        pg_sslrootcert = os.getenv("POSTGRES_SSLROOTCERT")
        if pg_sslrootcert:
            query_params["sslrootcert"] = pg_sslrootcert
    if query_params:
        url += "?" + urllib.parse.urlencode(query_params)
    return url


def _model_path() -> str:
    return os.path.join(os.path.dirname(__file__), "..", "..", "rbac_model.conf")


def _add_missing_policies(enforcer, existing) -> None:
    """Add any default policies not yet present in the enforcer."""
    existing_set = {tuple(p) for p in existing}
    added = 0
    for role, domain, resource, action in _DEFAULT_POLICIES:
        if (role, domain, resource, action) not in existing_set:
            enforcer.add_policy(role, domain, resource, action)
            added += 1
    existing_groups = {tuple(g) for g in enforcer.get_named_grouping_policy("g")}
    for parent_role, child_role, domain in _DEFAULT_ROLE_HIERARCHY:
        if (parent_role, child_role, domain) not in existing_groups:
            enforcer.add_grouping_policy(parent_role, child_role, domain)
            added += 1
    if added:
        enforcer.save_policy()
        logger.info("Added %d missing default Casbin policies.", added)
    else:
        logger.info("Casbin policies already present (%d rules), all defaults satisfied.", len(existing))


def _seed_default_policies(enforcer: casbin.Enforcer) -> None:
    """Seed default permission and role-hierarchy policies when the table is empty.
    
    Also handles migration from non-domain to domain-based model by checking
    if existing policies have the old 3-field format and re-seeding.
    Adds any missing default policies for existing installations.
    """
    existing = enforcer.get_policy()
    if existing:
        needs_migration = any(len(p) == 3 for p in existing)
        if needs_migration:
            logger.info("Detected old non-domain Casbin policies, migrating to domain-based format...")
            enforcer.clear_policy()
        else:
            _add_missing_policies(enforcer, existing)
            return

    logger.info("Seeding default Casbin RBAC policies …")

    for role, domain, resource, action in _DEFAULT_POLICIES:
        enforcer.add_policy(role, domain, resource, action)

    for parent_role, child_role, domain in _DEFAULT_ROLE_HIERARCHY:
        enforcer.add_grouping_policy(parent_role, child_role, domain)

    enforcer.save_policy()
    logger.info("Default Casbin policies seeded successfully.")


def get_enforcer() -> casbin.Enforcer:
    """Return the module-level Casbin enforcer, creating it on first call."""
    global _enforcer
    if _enforcer is not None:
        return _enforcer

    with _lock:
        if _enforcer is not None:
            return _enforcer

        db_url = _build_db_url()
        model_path = _model_path()
        logger.info("Initialising Casbin enforcer (model=%s)", model_path)

        engine = create_engine(
            db_url,
            pool_pre_ping=True,
            pool_recycle=300,
        )
        adapter = Adapter(engine)
        _enforcer = casbin.Enforcer(model_path, adapter)

        def _domain_match(key1: str, key2: str) -> bool:
            return key1 == key2 or key2 == "*"

        _enforcer.add_named_domain_matching_func("g", _domain_match)

        _seed_default_policies(_enforcer)
        _enforcer.load_policy()

        logger.info("Casbin enforcer ready.")
        return _enforcer


def reload_if_stale() -> None:
    """Reload policy from DB if the Redis version counter indicates staleness."""
    global _cached_version
    try:
        redis_client = get_redis_client()
        version = (redis_client.get(POLICY_VERSION_KEY) or "0") if redis_client else None
    except Exception:
        version = None

    if version is None or version != _cached_version:
        with _lock:
            try:
                redis_client = get_redis_client()
                version = (redis_client.get(POLICY_VERSION_KEY) or "0") if redis_client else None
            except Exception:
                version = None
            if version is None or version != _cached_version:
                get_enforcer().load_policy()
                _cached_version = version


def enforce_with_reload(user_id: str, org_id: str, resource: str, action: str) -> bool:
    """Enforce a permission check, reloading policy only when the Redis version
    counter indicates another worker has written changes.

    Falls back to always-reload when Redis is unavailable (correctness over
    performance).
    """
    reload_if_stale()
    capped = _request_capped_to_viewer()
    with _lock:
        enforcer = get_enforcer()
        allowed = enforcer.enforce(user_id, org_id, resource, action)
        if allowed and capped:
            # A read-only MCP token never does more than a viewer could,
            # whatever its owner's role.
            allowed = enforcer.enforce(_VIEWER_ROLE, org_id, resource, action)
        return allowed


# Set by the MCP proxy for a read-only token. It can only narrow what the
# caller may do, so a client that forges it gains nothing.
ACCESS_CAP_HEADER = "X-Aurora-Access-Cap"
ACCESS_CAP_READ_ONLY = "read_only"
_VIEWER_ROLE = "viewer"


def _request_capped_to_viewer() -> bool:
    from flask import has_request_context, request

    return (
        has_request_context()
        and request.headers.get(ACCESS_CAP_HEADER) == ACCESS_CAP_READ_ONLY
    )


def increment_policy_version() -> None:
    """Bump the Redis policy version counter so other workers know to reload."""
    global _cached_version
    with _lock:
        redis_client = get_redis_client()
        if redis_client:
            new_version = str(redis_client.incr(POLICY_VERSION_KEY))
            _cached_version = new_version


def assign_role_to_user(user_id: str, role: str, org_id: str) -> None:
    """Replace all roles for a user in an org with a single new role."""
    with _lock:
        reload_if_stale()
        enforcer = get_enforcer()
        current_roles = enforcer.get_roles_for_user_in_domain(user_id, org_id)
        for old_role in current_roles:
            if old_role != role:
                enforcer.remove_grouping_policy(user_id, old_role, org_id)
        if role not in current_roles:
            enforcer.add_grouping_policy(user_id, role, org_id)
        enforcer.save_policy()
    increment_policy_version()
    logger.info("Assigned role %s to user %s in org %s (replaced: %s)", sanitize(role), sanitize(user_id), sanitize(org_id), current_roles)


def remove_role_from_user(user_id: str, role: str, org_id: str) -> None:
    """Remove a role from a user within an org (domain)."""
    with _lock:
        reload_if_stale()
        enforcer = get_enforcer()
        enforcer.remove_grouping_policy(user_id, role, org_id)
        enforcer.save_policy()
    increment_policy_version()
    logger.info("Removed role %s from user %s in org %s", sanitize(role), sanitize(user_id), sanitize(org_id))


def get_user_roles_in_org(user_id: str, org_id: str) -> list[str]:
    """Get all roles assigned to a user in a specific org."""
    reload_if_stale()
    with _lock:
        enforcer = get_enforcer()
        return enforcer.get_roles_for_user_in_domain(user_id, org_id)


def revoke_role_from_user(user_id: str, role: str, org_id: str, fallback: str = "viewer") -> str:
    """Revoke a specific role from a user in an org, assigning fallback if none remain.

    Returns the user's effective role after the revocation.
    """
    with _lock:
        reload_if_stale()
        enforcer = get_enforcer()
        enforcer.remove_grouping_policy(user_id, role, org_id)
        remaining = enforcer.get_roles_for_user_in_domain(user_id, org_id)
        if not remaining:
            enforcer.add_grouping_policy(user_id, fallback, org_id)
            effective_role = fallback
        else:
            effective_role = remaining[0]
        enforcer.save_policy()
    increment_policy_version()
    logger.info("Revoked role %s from user %s in org %s (now: %s)",
                sanitize(role), sanitize(user_id), sanitize(org_id), sanitize(effective_role))
    return effective_role
