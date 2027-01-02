"""
Aurora Flask Application - Main Entry Point
This file initializes the Flask app, registers blueprints, and starts the server.
All business logic is contained in blueprint modules under routes/
"""
# Import dotenv early and load env vars before other imports rely on them
from dotenv import load_dotenv 

# Load environment variables from the project root .env file
load_dotenv()

# Same-uid children (agent commands, MCP servers) must not read this process's
# env from /proc. Under gunicorn --preload this runs in the master, so the
# forked workers inherit it.
from utils.security.subprocess_env import deny_same_uid_proc_access
deny_same_uid_proc_access()

import logging
import os
import sys
import secrets
from flask import Flask, request, jsonify
from utils.auth.internal_key import require_internal_secret
from utils.auth.internal_service import bind_request_organization, check_internal_service_secret
from utils.auth.rbac_decorators import require_auth_only
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
from utils.db.db_utils import ensure_database_exists, initialize_tables
from utils.log_sanitizer import sanitize

# Configure logging first, before importing any modules.
#
# IMPORTANT: sys.stdout must be passed explicitly to StreamHandler.
# The default (no argument) routes to sys.stderr, which causes GCP
# Cloud Logging to classify ALL log lines — including INFO/DEBUG — as
# ERROR severity, generating false-positive error-log-spike alerts (INC-445).
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
# Silence verbose loggers
logging.getLogger('werkzeug').setLevel(logging.INFO)
logging.getLogger('utils.auth.stateless_auth').setLevel(logging.INFO)


# Initialize Flask application
from jinja2 import ChoiceLoader, FileSystemLoader
github_template_path = os.path.join(os.path.dirname(__file__), "connectors/github_templates")
bitbucket_template_path = os.path.join(os.path.dirname(__file__), "connectors/bitbucket_templates")
app = Flask(__name__, template_folder=github_template_path)
app.jinja_loader = ChoiceLoader([
    FileSystemLoader(github_template_path),
    FileSystemLoader(bitbucket_template_path),
])

# Ensure correct scheme (http/https) behind reverse proxy or load balancer
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(24)
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_PERMANENT"] = False  
app.config["SESSION_FILE_DIR"] = "/tmp/flask_session"  
app.config['MAX_CONTENT_LENGTH'] = 1000 * 1024 * 1024  # 1 GB max file size

# Start MCP preloader service for faster chat responses
try:
    from chat.backend.agent.tools.mcp_preloader import start_mcp_preloader
    mcp_preloader = start_mcp_preloader()
    logging.info("MCP Preloader service started successfully")
except Exception as e:
    logging.warning(f"Failed to start MCP preloader service: {e}")

# Initialize rate limiter for API protection
from utils.web.limiter_ext import limiter, register_rate_limit_handlers
limiter.init_app(app)
logging.info("Rate limiter initialized successfully")
register_rate_limit_handlers(app)

FRONTEND_URL = os.getenv("FRONTEND_URL")

# Configure CORS
CORS(app, origins=FRONTEND_URL, supports_credentials=True, 
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
     resources={
         r"/aws/*": {"origins": FRONTEND_URL, "supports_credentials": True, 
                    "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID", 
                                    "Authorization", "X-Provider-Preference"], 
                    "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/azure/*": {"origins": FRONTEND_URL, "supports_credentials": True, 
                      "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID", 
                                      "Authorization", "X-Provider-Preference"], 
                      "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/github/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                       "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/bitbucket/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                          "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                            "Authorization", "X-Provider-Preference"],
                          "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/slack/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/teams/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/google-chat/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                             "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                               "Authorization", "X-Provider-Preference"],
                             "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/grafana/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                         "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                            "Authorization", "X-Provider-Preference"],
                         "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/datadog/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "DELETE", "OPTIONS", "PATCH"]},
        r"/splunk/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/elastic/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                        "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                          "Authorization", "X-Provider-Preference"],
                        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
        r"/mcp/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                    "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                      "Authorization", "X-Provider-Preference"],
                    "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/incidentio/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                           "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                             "Authorization", "X-Provider-Preference"],
                           "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
         r"/bigpanda/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                          "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                            "Authorization", "X-Provider-Preference"],
                          "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/pagerduty/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                         "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                           "Authorization", "X-Provider-Preference"],
                         "methods": ["GET", "POST", "DELETE", "OPTIONS", "PATCH"]},
        r"/servicenow/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                           "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                             "Authorization", "X-Provider-Preference"],
                           "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
        r"/opsgenie/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                         "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With",
                                           "X-User-ID", "Authorization", "X-Provider-Preference"],
                         "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/jenkins/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                        "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                          "Authorization", "X-Provider-Preference"],
                        "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/rabbitmq/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                         "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                           "Authorization", "X-Provider-Preference"],
                         "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/spinnaker/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                        "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                          "Authorization", "X-Provider-Preference"],
                        "methods": ["GET", "POST", "DELETE", "OPTIONS", "PATCH"]},
        r"/ovh_api/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
        r"/scaleway_api/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                            "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                              "Authorization", "X-Provider-Preference"],
                            "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
       r"/tailscale_api/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                             "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                               "Authorization", "X-Provider-Preference"],
                             "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
       r"/cloudflare_api/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                              "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                                "Authorization", "X-Provider-Preference"],
                              "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
       r"/flyio_api/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                         "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                           "Authorization", "X-Provider-Preference"],
                         "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/api/ssh-keys*": {"origins": FRONTEND_URL, "supports_credentials": True,
                            "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                              "Authorization", "X-Provider-Preference"],
                            "methods": ["GET", "POST", "PATCH", "DELETE", "OPTIONS"]},
       r"/api/vms/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                       "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                         "Authorization", "X-Provider-Preference"],
                       "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]},
        r"/api/graph/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                          "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID",
                                            "Authorization", "X-Provider-Preference"],
                          "methods": ["GET", "POST", "DELETE", "OPTIONS"]},
        r"/api/prediscovery/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                                 "allow_headers": ["Content-Type", "X-Requested-With", "X-User-ID",
                                                   "Authorization"],
                                 "methods": ["GET", "POST", "OPTIONS"]},
        r"/*": {"origins": FRONTEND_URL, "supports_credentials": True,
                "allow_headers": ["Content-Type", "X-Provider", "X-Requested-With", "X-User-ID", 
                                "Authorization", "X-Provider-Preference", "X-Org-ID", "X-Internal-Secret"], 
                "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"]}
     }
)

# ============================================================================
# Internal API Secret Verification
# ============================================================================
# Ensures requests originate from the Next.js frontend (or another trusted
# internal service) rather than from an unauthenticated external caller.

_INTERNAL_API_SECRET = require_internal_secret()

_OPEN_PATHS = frozenset(
    ("/api/auth/login", "/api/auth/register", "/api/auth/handoff")
)

_HEALTH_PATH = "/health"

_OPEN_PREFIXES = (
    _HEALTH_PATH,
    "/callback",
    # GitHub App install callback — verified via signed state token, not session.
    "/github/app/install/callback",
    # One-click website signup (hosted only) — start is a public entry point,
    # callback is verified via signed state + GitHub-verified installation.
    "/github/app/signup/start",
    "/github/app/signup/callback",
    "/github/app/signup/complete",
    "/github/app/link-pending/confirm",
    # SAML SSO — browser/IdP hit these directly. /acs is verified by the IdP's
    # signature plus a request ID bound to this browser; /discover is not open.
    "/api/auth/saml/login/",
    "/api/auth/saml/acs/",
    "/api/auth/saml/metadata/",
    # SCIM provisioning — called by the IdP with the organization's SCIM
    # bearer token (routes/scim/scim_routes.py), never by a session.
    "/scim/v2/",
    "/github/webhook",
    # OAuth callback — registered only when GITHUB_AUTH_MODE allows OAuth, but
    # listed here unconditionally so the gate applies even if OAuth flips on
    # at runtime.
    "/github/callback",
    "/bitbucket/callback",
    # Bitbucket Incident Prevention webhook — verified via per-org HMAC
    # (X-Hub-Signature), not session.
    "/bitbucket/webhook/",
    "/slack/callback",
    # Website "Add to Slack" and "Sign in with Slack" (hosted only): public
    # entry points that only redirect to Slack with a signed state.
    "/slack/signup/start",
    "/slack/signin/start",
    "/slack/signin/available",
    "/slack/events",
    "/slack/interactions",
    "/teams/callback",
    "/teams/messages",
    "/pagerduty/oauth/callback",
    "/google-chat/callback",
    "/google-chat/events",
    "/datadog/webhook/",
    "/grafana/alerts/webhook/",
    "/splunk/alerts/webhook/",
    "/elastic/alerts/webhook/",
    "/netdata/alerts/webhook/",
    "/bigpanda/webhook/",
    "/dynatrace/webhook/",
    "/newrelic/webhook/",
    "/sentry/webhook/",
    "/pagerduty/webhook/",
    "/opsgenie/webhook/",
    "/jenkins/webhook/",
    "/cloudbees/webhook/",
    "/spinnaker/webhook/",
    "/jira/webhook/",
    "/incidentio/alerts/webhook/",
    # ServiceNow Business Rule webhook — verified via the per-user shared secret, not session.
    "/servicenow/webhook/",
    # Webhook alert sources (services/alert_sources): each delivery is checked
    # against a per-connection secret or the platform's signature, not a session.
    "/gcpmonitoring/webhook/",
    "/ocimonitoring/webhook/",
    "/vercel/webhook/",
    "/railway/webhook/",
    "/rootly/webhook/",
    "/ovh_api/ovh/oauth2/callback",
    "/azure/setup-script",
    "/azure/setup-script-ps1",
    "/aws/setup-script",
    "/aws/setup-role",
    "/aws/setup-script-ps1",
    "/aws/setup-role-ps1",
    "/aws/cloudwatch/webhook/",
    # The aurora CLI on an engineer's laptop: authenticated by its own Bearer
    # token (routes/laptop/laptop_cli_routes.py), never by a session.
    "/cli/v1/",
    # Inbound texts from Linq — verified via the Standard Webhooks signature, not session.
    "/text/inbound",
)

# An alert webhook's address names the member who connected the tool; once
# that member is removed it stands for the admin who took the connector over.
from services.member_handover import webhook_address_follows_owner
app.url_value_preprocessor(webhook_address_follows_owner)


@app.before_request
def verify_internal_api_secret():
    """Reject requests that don't carry a valid INTERNAL_API_SECRET header.

    Public sign-in, health and provider callbacks remain reachable after startup
    validates the service credential. Public requests discard unverified identity.
    """
    path = request.path
    exempt = request.method == "OPTIONS" or path in _OPEN_PATHS or any(
        path == prefix or path.startswith(prefix + '/') or (prefix.endswith('/') and path.startswith(prefix))
        for prefix in _OPEN_PREFIXES
    )
    return check_internal_service_secret(_INTERNAL_API_SECRET, exempt=exempt)

# ============================================================================
# Tenant Isolation Middleware - Validates X-User-ID / X-Org-ID Pairing
# ============================================================================

def _audit_tenant_failure(user_id, org_id, action, reason, detail=None) -> None:
    """Best-effort audit log for tenant isolation failures."""
    try:
        from routes.audit_routes import record_audit_event
        payload = {"reason": reason, **(detail or {})}
        record_audit_event(org_id or "", user_id or "", action, "auth", None, payload, request)
    except Exception:
        logging.getLogger(__name__).debug(
            "Could not record tenant audit event", exc_info=True
        )

@app.before_request
def enforce_user_org_binding():
    return bind_request_organization(_audit_tenant_failure)


@app.before_request
def enforce_mcp_connector_access():
    """An MCP token reaches a connector only if its owner's role or team may."""
    from utils.auth import mcp_access

    if request.method == "OPTIONS" or not mcp_access.is_mcp_call(request.headers):
        return None
    user_id = request.headers.get("X-User-ID")
    if not user_id:
        return None
    denial = request.url_rule and mcp_access.route_refusal(
        app.view_functions[request.endpoint], request.method, request.url_rule.rule, request.headers
    ) or mcp_access.denial_for(
        user_id, request.path, mcp_access.is_read_only(request.headers)
    )
    may_i = request.headers.get("X-Aurora-May-I")  # asked before a person is asked for a YES
    if may_i and not denial and request.url_rule:
        from utils.web.operations import in_words, may_run
        denial = None if may_run(app.view_functions[request.endpoint], user_id) else "Their role does not allow this."
    if denial:
        return jsonify({"error": denial}), 403
    if may_i and request.url_rule:
        return jsonify({"does": in_words(app.view_functions[request.endpoint], request.url_rule.rule, request.method),
                        "to_one": bool(request.view_args)})
    return None


# ============================================================================
# Register Blueprints - Organized by Domain
# ============================================================================

# --- Core Service Routes ---
from routes.llm_config import llm_config_bp
from routes.auth_routes import auth_bp
from routes.admin_routes import admin_bp

app.register_blueprint(llm_config_bp)  # LLM provider configuration routes
app.register_blueprint(auth_bp)  # Auth.js authentication routes
app.register_blueprint(admin_bp)  # RBAC admin routes

# --- Organization Management Routes ---
from routes.org_routes import org_bp
app.register_blueprint(org_bp)

# --- SAML SSO Routes ---
# /login and /acs are hit by the browser directly and /login writes a request
# row per hit, so they get a tighter per-IP budget than the global default.
from routes.sso_routes import saml_bp, saml_discover_bp, org_sso_bp
from utils.web.limiter_ext import get_public_auth_rate_limit_key
limiter.limit("30 per minute;300 per hour")(saml_bp)
limiter.limit("10 per minute;60 per hour", key_func=get_public_auth_rate_limit_key)(saml_discover_bp)
app.register_blueprint(saml_bp)
app.register_blueprint(saml_discover_bp)
app.register_blueprint(org_sso_bp)

# --- SCIM provisioning ---
# An IdP's first sync sends a few requests per user from a handful of
# addresses, which the general per-IP limits would stop part-way.
from routes.scim.scim_routes import scim_bp
limiter.limit("600 per minute")(scim_bp)
app.register_blueprint(scim_bp)

# --- Command Policy Routes ---
from routes.command_policies import command_policies_bp
app.register_blueprint(command_policies_bp)

# --- Tool Permissions Routes ---
from routes.tool_permissions import tool_permissions_bp
app.register_blueprint(tool_permissions_bp)

from routes.connector_access import connector_access_bp
app.register_blueprint(connector_access_bp)

from routes.org_teams import org_teams_bp
app.register_blueprint(org_teams_bp)

# --- GitHub Integration Routes (App-first, OAuth gated by GITHUB_AUTH_MODE) ---
from routes.github.github_user_repos import github_user_repos_bp
from routes.github.github_repo_selection import github_repo_selection_bp
from routes.github.github_webhook import github_webhook_bp
from routes.github.github_app import github_app_bp
from routes.github.github_oauth import github_oauth_bp
from routes.github.github_signup import github_signup_bp
app.register_blueprint(github_user_repos_bp, url_prefix="/github")
app.register_blueprint(github_repo_selection_bp, url_prefix="/github")
app.register_blueprint(github_webhook_bp, url_prefix="/github")
app.register_blueprint(github_app_bp, url_prefix="/github")
app.register_blueprint(github_oauth_bp, url_prefix="/github")
# Public, unauthenticated entry points: /start mints a signed state per hit and
# /callback fans out to GitHub + a provisioning transaction, so give them a
# much tighter per-IP budget than the global default. Applied here (not in the
# route module) so the blueprint stays importable in the lightweight test env,
# which has no flask_limiter.
limiter.limit("10 per minute;30 per hour")(github_signup_bp)
app.register_blueprint(github_signup_bp, url_prefix="/github")

# --- GitLab Integration Routes ---
from routes.gitlab.gitlab_routes import gitlab_bp
app.register_blueprint(gitlab_bp, url_prefix="/gitlab")

# --- kubectl Agent Token Routes ---
from routes.kubectl_token_routes import kubectl_token_bp
app.register_blueprint(kubectl_token_bp)

# --- Kubeconfig Upload Routes (KUBECONFIG_UPLOAD_ENABLED, off by default) ---
from utils.kubectl.uploaded_config import upload_enabled as _kubeconfig_upload_enabled
if _kubeconfig_upload_enabled():
    from routes.kubeconfig.kubeconfig_routes import kubeconfig_bp
    app.register_blueprint(kubeconfig_bp)
elif os.getenv("KUBECONFIG_UPLOAD_ENABLED", "false").strip().lower() == "true":
    logging.getLogger(__name__).warning(
        "KUBECONFIG_UPLOAD_ENABLED is true but ENABLE_POD_ISOLATION is not: kubeconfig upload stays off. "
        "An uploaded kubeconfig runs only in a terminal pod."
    )

# --- MCP API Token Routes ---
from routes.mcp_token_routes import mcp_token_bp
app.register_blueprint(mcp_token_bp)

# --- Laptop (aurora CLI) Routes ---
from routes.laptop.laptop_cli_routes import laptop_cli_bp
from routes.laptop.laptop_routes import laptop_bp
app.register_blueprint(laptop_cli_bp)
app.register_blueprint(laptop_bp)

# --- Slack Integration Routes ---
from routes.slack.slack_routes import slack_bp
from routes.slack.slack_events import slack_events_bp
from routes.slack.slack_channels import slack_channels_bp
app.register_blueprint(slack_bp, url_prefix="/slack")
app.register_blueprint(slack_events_bp, url_prefix="/slack")
app.register_blueprint(slack_channels_bp, url_prefix="/slack")
# Website "Add to Slack" entry point: public and mints a signed state per hit,
# so it gets the same tight per-IP budget as the GitHub signup routes.
from routes.slack.slack_signup import slack_signup_bp
limiter.limit("10 per minute;30 per hour")(slack_signup_bp)
app.register_blueprint(slack_signup_bp, url_prefix="/slack")
# "Sign in with Slack": the start route carries its own per-IP limit.
from routes.slack.slack_signin import slack_signin_bp
app.register_blueprint(slack_signin_bp, url_prefix="/slack")

# --- Microsoft Teams Integration Routes ---
from routes.teams.teams_routes import teams_bp
from routes.teams.teams_events import teams_events_bp
from routes.teams.teams_channels import teams_channels_bp
app.register_blueprint(teams_bp, url_prefix="/teams")
app.register_blueprint(teams_events_bp, url_prefix="/teams")
app.register_blueprint(teams_channels_bp, url_prefix="/teams")

# --- Google Chat Integration Routes ---
from routes.google_chat.google_chat_routes import google_chat_bp
from routes.google_chat.google_chat_events import google_chat_events_bp
app.register_blueprint(google_chat_bp, url_prefix="/google-chat")
app.register_blueprint(google_chat_events_bp, url_prefix="/google-chat")

# --- Jenkins Integration Routes ---
from routes.jenkins import bp as jenkins_bp  # noqa: F401
import routes.jenkins.tasks  # noqa: F401
app.register_blueprint(jenkins_bp, url_prefix="/jenkins")

# --- CloudBees CI Integration Routes (reuses Jenkins connector) ---
from routes.cloudbees import bp as cloudbees_bp  # noqa: F401
app.register_blueprint(cloudbees_bp, url_prefix="/cloudbees")

# --- Spinnaker Integration Routes ---
from utils.flags.feature_flags import is_spinnaker_enabled
if is_spinnaker_enabled():
    from routes.spinnaker import bp as spinnaker_bp
    import routes.spinnaker.tasks  # noqa: F401
    app.register_blueprint(spinnaker_bp, url_prefix="/spinnaker")

# --- Grafana Integration Routes ---
from routes.grafana import bp as grafana_bp  # noqa: F401
# Import Grafana tasks for Celery registration
import routes.grafana.tasks  # noqa: F401
app.register_blueprint(grafana_bp, url_prefix="/grafana")

# --- Datadog Integration Routes ---
from routes.datadog import bp as datadog_bp  # noqa: F401
import routes.datadog.tasks  # noqa: F401
app.register_blueprint(datadog_bp, url_prefix="/datadog")

# --- Netdata Integration Routes ---
from routes.netdata import bp as netdata_bp  # noqa: F401
import routes.netdata.tasks  # noqa: F401
app.register_blueprint(netdata_bp, url_prefix="/netdata")

# --- Splunk Integration Routes ---
from routes.splunk import bp as splunk_bp, search_bp as splunk_search_bp  # noqa: F401
import routes.splunk.tasks  # noqa: F401
app.register_blueprint(splunk_bp, url_prefix="/splunk")
app.register_blueprint(splunk_search_bp, url_prefix="/splunk")

# --- Elastic Cloud Integration Routes ---
from routes.elastic import bp as elastic_bp, search_bp as elastic_search_bp
app.register_blueprint(elastic_bp, url_prefix="/elastic")
app.register_blueprint(elastic_search_bp, url_prefix="/elastic")

# --- Custom MCP server connector routes (Aurora as MCP client) ---
from routes.mcp import bp as mcp_servers_bp
app.register_blueprint(mcp_servers_bp, url_prefix="/mcp")

# --- incident.io Integration Routes ---
from routes.incidentio import bp as incidentio_bp  # noqa: F401
import routes.incidentio.tasks  # noqa: F401
app.register_blueprint(incidentio_bp, url_prefix="/incidentio")

# --- ServiceNow Integration Routes ---
from routes.servicenow import bp as servicenow_bp  # noqa: F401
import routes.servicenow.tasks  # noqa: F401
app.register_blueprint(servicenow_bp, url_prefix="/servicenow")

# --- Coroot Integration Routes ---
from routes.coroot import bp as coroot_bp  # noqa: F401
app.register_blueprint(coroot_bp, url_prefix="/coroot")

# --- RabbitMQ Integration Routes ---
from routes.rabbitmq import bp as rabbitmq_bp  # noqa: F401
app.register_blueprint(rabbitmq_bp, url_prefix="/rabbitmq")

# --- SQL Server Routes ---
from routes.sqlserver import bp as sqlserver_bp  # noqa: F401
app.register_blueprint(sqlserver_bp, url_prefix="/sqlserver")

# --- Redis Routes ---
from routes.redis import bp as redis_bp  # noqa: F401
app.register_blueprint(redis_bp, url_prefix="/redis")

# --- ThousandEyes Integration Routes ---
from routes.thousandeyes import bp as thousandeyes_bp  # noqa: F401
app.register_blueprint(thousandeyes_bp, url_prefix="/thousandeyes")

# --- Dynatrace Integration Routes ---
from routes.dynatrace import bp as dynatrace_bp  # noqa: F401
import routes.dynatrace.tasks  # noqa: F401
app.register_blueprint(dynatrace_bp, url_prefix="/dynatrace")

# --- Webhook alert sources: Google Cloud Monitoring, Oracle Cloud Monitoring, Vercel, Railway, Rootly ---
from routes.gcpmonitoring import bp as gcpmonitoring_bp  # noqa: F401
app.register_blueprint(gcpmonitoring_bp, url_prefix="/gcpmonitoring")

from routes.ocimonitoring import bp as ocimonitoring_bp  # noqa: F401
app.register_blueprint(ocimonitoring_bp, url_prefix="/ocimonitoring")

from routes.vercel import bp as vercel_bp  # noqa: F401
app.register_blueprint(vercel_bp, url_prefix="/vercel")

from routes.railway import bp as railway_bp  # noqa: F401
app.register_blueprint(railway_bp, url_prefix="/railway")
from routes.rootly import bp as rootly_bp  # noqa: F401
app.register_blueprint(rootly_bp, url_prefix="/rootly")

# --- BigPanda Integration Routes ---
from routes.bigpanda import bp as bigpanda_bp  # noqa: F401
import routes.bigpanda.tasks  # noqa: F401
app.register_blueprint(bigpanda_bp, url_prefix="/bigpanda")

# --- New Relic Integration Routes ---
from routes.newrelic import bp as newrelic_bp  # noqa: F401
app.register_blueprint(newrelic_bp, url_prefix="/newrelic")
import routes.newrelic.tasks  # noqa: F401

# --- Sentry Integration Routes ---
from routes.sentry import bp as sentry_bp  # noqa: F401
app.register_blueprint(sentry_bp, url_prefix="/sentry")
from routes.sentry import tasks as _sentry_tasks  # noqa: F401

# --- PagerDuty Integration Routes ---
from routes.pagerduty.pagerduty_routes import pagerduty_bp  # noqa: F401
app.register_blueprint(pagerduty_bp, url_prefix="/pagerduty")

# --- OpsGenie Integration Routes ---
from routes.opsgenie import bp as opsgenie_bp  # noqa: F401
import routes.opsgenie.tasks  # noqa: F401
app.register_blueprint(opsgenie_bp, url_prefix="/opsgenie")

# --- Memory Routes ---
from routes.memory import memory_bp  # noqa: F401
app.register_blueprint(memory_bp, url_prefix="/api/memory")


# --- Confluence Integration Routes ---
from routes.confluence import bp as confluence_bp  # noqa: F401
app.register_blueprint(confluence_bp, url_prefix="/confluence")

# --- Unified Atlassian Routes (Confluence + Jira OAuth) ---
# Confluence is always on, so the shared OAuth routes always register.
from routes.atlassian import bp as atlassian_bp  # noqa: F401
app.register_blueprint(atlassian_bp, url_prefix="/atlassian")

# --- Jira Integration Routes ---
from routes.jira import bp as jira_bp  # noqa: F401
app.register_blueprint(jira_bp, url_prefix="/jira")

# --- SharePoint Integration Routes ---
from utils.flags.feature_flags import is_sharepoint_enabled
if is_sharepoint_enabled():
    from routes.sharepoint import bp as sharepoint_bp  # noqa: F401
    app.register_blueprint(sharepoint_bp, url_prefix="/sharepoint")

# --- Notion Integration Routes ---
# Always registered (no feature flag): frontend gates via isNotionEnabled(),
# but backend routes must remain reachable so OAuth callbacks work in all envs.
from routes.notion import bp as notion_bp  # noqa: F401
app.register_blueprint(notion_bp, url_prefix="/notion")

# --- Bitbucket Integration Routes ---
from routes.bitbucket.bitbucket import bitbucket_bp
from routes.bitbucket.bitbucket_browsing import bitbucket_browsing_bp
from routes.bitbucket.bitbucket_selection import bitbucket_selection_bp
from routes.bitbucket.bitbucket_webhook import bitbucket_webhook_bp
app.register_blueprint(bitbucket_bp, url_prefix="/bitbucket")
app.register_blueprint(bitbucket_browsing_bp, url_prefix="/bitbucket")
app.register_blueprint(bitbucket_selection_bp, url_prefix="/bitbucket")
app.register_blueprint(bitbucket_webhook_bp, url_prefix="/bitbucket")

# --- Incidents Routes ---
from routes.incidents_routes import incidents_bp
from routes.incidents_sse import incidents_sse_bp
app.register_blueprint(incidents_bp)
app.register_blueprint(incidents_sse_bp)
from routes.incidents_findings import findings_bp
app.register_blueprint(findings_bp)

from routes.actions import actions_bp
app.register_blueprint(actions_bp, url_prefix="/api/actions")

from routes.detection import detection_bp
app.register_blueprint(detection_bp, url_prefix="/api/detection")

from routes.postmortem_routes import postmortem_bp
app.register_blueprint(postmortem_bp)

from routes.artifact_routes import artifact_bp
app.register_blueprint(artifact_bp)

# --- SRE Metrics Routes ---
from routes.metrics_routes import metrics_bp
app.register_blueprint(metrics_bp)

# --- Visualization Streaming Routes ---
from routes.visualization_stream import visualization_bp
app.register_blueprint(visualization_bp)

# --- Monitor Routes (Agent Fleet / Waterfall) ---
from routes.monitor.fleet_routes import fleet_bp
from routes.monitor.waterfall_routes import waterfall_bp
from routes.monitor.chat_audit_routes import chat_audit_bp
app.register_blueprint(fleet_bp)
app.register_blueprint(waterfall_bp)
app.register_blueprint(chat_audit_bp)

# --- Audit Log Routes ---
from routes.audit_routes import audit_bp
app.register_blueprint(audit_bp)

# --- User & Auth Routes ---
from routes.user_preferences import user_preferences_bp
from routes.user_connections import user_connections_bp
from routes.account_management import account_management_bp
from routes.health_routes import health_bp
from routes.llm_usage_routes import llm_usage_bp
from routes.model_routing_routes import model_routing_bp
from routes.aws import bp as aws_bp
from routes.rca_emails import rca_emails_bp
from routes.rca_phones import rca_phones_bp
from routes.text_inbound import text_inbound_bp
from routes.ssh_keys import bp as ssh_keys_bp
from routes.vms import bp as vms_bp

app.register_blueprint(user_preferences_bp)
app.register_blueprint(health_bp, url_prefix=_HEALTH_PATH) # NEW: Health check endpoint
app.register_blueprint(llm_usage_bp)
app.register_blueprint(model_routing_bp)
app.register_blueprint(aws_bp)  # Primary AWS routes at root
app.register_blueprint(rca_emails_bp)  # RCA email management routes
app.register_blueprint(rca_phones_bp)  # Phone numbers for incident texts
app.register_blueprint(text_inbound_bp)  # Inbound texts (Linq webhook, signature-verified)
app.register_blueprint(ssh_keys_bp)  # SSH key management routes
app.register_blueprint(vms_bp)  # VM management routes

app.register_blueprint(user_connections_bp)
app.register_blueprint(account_management_bp)

# --- Unified Connector Status ---
from routes.connector_status import connector_status_bp
app.register_blueprint(connector_status_bp)

# --- Monitoring & Logging Routes ---
from routes.chat_routes import chat_bp

app.register_blueprint(chat_bp, url_prefix="/chat_api")

# ============================================================================
# Register Cloud Provider Blueprints (Organized Subpackages)
# ============================================================================

# --- GCP Routes ---
from routes.gcp import bp as gcp_auth_bp
from routes.gcp.projects import gcp_projects_bp
from routes.gcp.billing import gcp_billing_bp
from routes.gcp.root_project import root_project_bp

app.register_blueprint(gcp_auth_bp)
app.register_blueprint(gcp_projects_bp)
app.register_blueprint(gcp_billing_bp)
app.register_blueprint(root_project_bp)

# --- AWS Routes ---
# AWS blueprint already registered above with url_prefix="/aws_api"

# --- Azure Routes ---
from routes.azure import bp as azure_bp
app.register_blueprint(azure_bp)

# --- OVH Routes ---
from utils.flags.feature_flags import is_ovh_enabled
if is_ovh_enabled():
    from routes.ovh import ovh_bp
    app.register_blueprint(ovh_bp, url_prefix="/ovh_api")

# --- Scaleway Routes ---
from routes.scaleway import scaleway_bp
app.register_blueprint(scaleway_bp, url_prefix="/scaleway_api")

# --- Tailscale Routes ---
from routes.tailscale import tailscale_bp
app.register_blueprint(tailscale_bp, url_prefix="/tailscale_api")

# --- Cloudflare Routes ---
from routes.cloudflare import cloudflare_bp
app.register_blueprint(cloudflare_bp, url_prefix="/cloudflare_api")

# --- Fly.io Routes ---
from routes.flyio import flyio_bp
app.register_blueprint(flyio_bp, url_prefix="/flyio_api")

# --- Oracle Cloud (OCI) Routes ---
from routes.oci import oci_bp
app.register_blueprint(oci_bp, url_prefix="/oci_api")

from routes.terraform import terraform_workspace_bp
app.register_blueprint(terraform_workspace_bp)

# --- Health & Monitoring Routes ---
# health_bp already imported and registered above

# --- Graph / Service Discovery Routes ---
from routes.graph_routes import graph_bp
app.register_blueprint(graph_bp)

# --- Prediscovery Routes ---
from routes.prediscovery import bp as prediscovery_bp
app.register_blueprint(prediscovery_bp, url_prefix="/api/prediscovery")

# --- Onboarding Routes ---
from routes.onboarding_routes import onboarding_bp
app.register_blueprint(onboarding_bp, url_prefix="/api/onboarding")

# ============================================================================
# Global Error Handlers
# ============================================================================

logger = logging.getLogger(__name__)

@app.errorhandler(404)
def handle_not_found(error):
    return jsonify({"error": "Not found"}), 404

@app.errorhandler(500)
def handle_internal_error(error):
    logger.error(f"Unhandled server error: {error}", exc_info=True)
    return jsonify({"error": "Internal server error"}), 500


@app.route('/api/routes', methods=['GET'])
@require_auth_only
def list_api_routes(user_id):
    """Find an Aurora operation by what it does, among those the caller may run."""
    from utils.web.operations import find_operations
    limit = min(request.args.get("limit", 10, type=int), 1000)
    return jsonify({"operations": find_operations(app, user_id, request.args.get("q", ""), limit)})

@app.after_request
def name_the_operation(response):
    """Tell the MCP server which route a token's call reached, for the token's activity list."""
    if request.url_rule and request.headers.get("X-Aurora-Client"):
        response.headers["X-Aurora-Operation"] = f"{request.method} {request.url_rule.rule}"
    return response

# ============================================================================
# Main Application Runner
# ============================================================================

def initialize_app():
    # Acquire a session-level advisory lock so that concurrent gunicorn workers
    # serialise DDL (CREATE TABLE / ALTER TABLE) instead of deadlocking.
    from utils.db.db_utils import connect_to_db_as_admin
    from utils.db.migration_lock import (
        MIGRATION_LOCK_KEY,
        acquire_migration_lock,
        reset_migration_session,
        set_connection_autocommit,
    )
    conn = connect_to_db_as_admin()
    try:
        # The pool wrapper swallows `conn.autocommit = ...`, so set it on the
        # psycopg2 connection. Otherwise the wait sleeps inside a transaction.
        set_connection_autocommit(conn, True)
        acquire_migration_lock(conn)
        try:
            set_connection_autocommit(conn, False)
            ensure_database_exists()
            initialize_tables()
        finally:
            set_connection_autocommit(conn, True)
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
    finally:
        try:
            reset_migration_session(conn)
            # Next checkout expects a transactional connection
            set_connection_autocommit(conn, False)
        finally:
            conn.close()

    # Initialize Casbin RBAC enforcer (seeds default policies on first run)
    try:
        from utils.auth.enforcer import get_enforcer
        get_enforcer()
        logging.getLogger(__name__).info("Casbin RBAC enforcer initialized.")
    except Exception as e:
        logging.getLogger(__name__).warning("Casbin enforcer init deferred: %s", e)

    # Pre-flight GitHub App config validation (degraded-mode fallback).
    # Must NOT crash startup if env vars are missing — the auth router falls
    # back to OAuth-only mode and App-only routes (install/webhook) gate at
    # handler-time on app.config["GITHUB_APP_ENABLED"].
    try:
        from connectors.github_connector.config import validate_github_app_config
        enabled, missing = validate_github_app_config()
        app.config["GITHUB_APP_ENABLED"] = enabled
        if enabled:
            logging.getLogger(__name__).info("github_app_status=enabled")
        else:
            logging.getLogger(__name__).warning(
                "github_app_status=disabled missing=%s", missing
            )
    except Exception as e:
        # Defensive: never crash startup over a config check.
        app.config["GITHUB_APP_ENABLED"] = False
        logging.getLogger(__name__).warning(
            "github_app_status=disabled missing=['validation_error'] error_class=%s",
            type(e).__name__,
        )

# Always run initialization when module is imported (for Gunicorn and direct execution)
initialize_app()
