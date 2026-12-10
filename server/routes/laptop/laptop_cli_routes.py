"""The API the aurora CLI calls from an engineer's laptop.

These routes are reached from outside with a Bearer token and nothing else:
the laptop has no session and does not hold the internal secret. The token
names one install, and everything a request does is scoped to that install's
org. Identity headers are refused outright here, so a caller cannot pair its
own token with someone else's ids.
"""

import hashlib
import logging
from functools import wraps

from flask import Blueprint, g, jsonify, request

from services.laptop import accounts, anonymous_accounts_enabled, channel, findings, max_new_accounts_per_hour, runner_enabled, store
from services.detection import MONITORING_LEGACY, monitoring_version
from services.laptop import onboarding
from utils.web.limiter_ext import limiter

logger = logging.getLogger(__name__)

laptop_cli_bp = Blueprint("laptop_cli", __name__, url_prefix="/cli/v1")

_IDENTITY_HEADERS = ("X-User-ID", "X-Org-ID", "X-Internal-Secret")


def _bearer() -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.startswith("Bearer ") else ""


def _install_key() -> str:
    """Rate-limit bucket: one per token, so one laptop cannot starve another."""
    token = _bearer()
    if not token:
        return "laptop-ip:%s" % (request.headers.get("X-Forwarded-For", request.remote_addr or "")
                                 .split(",")[0].strip())
    return "laptop:%s" % hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]


@laptop_cli_bp.before_request
def _refuse_identity_headers():
    if not runner_enabled():
        return jsonify({"error": "The laptop runner is turned off on this install."}), 404
    if getattr(g, "had_internal_secret_header", False) or any(request.headers.get(name) for name in _IDENTITY_HEADERS):
        return jsonify({"error": "Identity headers are not accepted on this endpoint."}), 400
    return None


def require_install(view):
    """Resolve the Bearer token to an install and pass it as the first argument."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        install = store.resolve_token(_bearer())
        if install is None:
            return jsonify({"error": "Unknown or revoked laptop token.", "code": "UNAUTHORIZED"}), 401
        state = accounts.claim_state(install.org_id)
        if state.unclaimed and state.expired:
            return jsonify({
                "error": "This workspace was not claimed in time. Claim it to continue.",
                "code": "CLAIM_EXPIRED",
            }), 410
        # Connections taken later in this request are scoped to the install's org.
        g._org_id_resolved = install.org_id
        return view(install, *args, **kwargs)
    return wrapper


def _body() -> dict:
    """The JSON body when it is an object. Anything else (a list, a string, not JSON) is empty."""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _text(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


@laptop_cli_bp.route("/accounts", methods=["POST"])
@limiter.limit("3 per hour;10 per day")
def create_account():
    """Create an org with no sign-up and return the laptop's token. Claimed later."""
    if _bearer():
        return jsonify({"error": "This laptop already has a token."}), 400
    if not anonymous_accounts_enabled():
        return jsonify({
            "error": ("This Aurora does not create accounts from the CLI. Create a laptop token in "
                      "Aurora (Connectors > Laptops) and run: aurora setup --token <token>"),
            "code": "SIGNUP_REQUIRED",
        }), 403
    body = _body()
    try:
        # The limit above counts per caller, by an address the caller can set.
        # This one counts every workspace the install has made this hour.
        if accounts.created_last_hour() >= max_new_accounts_per_hour():
            return jsonify({
                "error": ("Aurora has created as many workspaces from the CLI as it allows in one hour. "
                          "Try again in an hour, or sign up in Aurora, create a laptop token "
                          "(Connectors > Laptops) and run: aurora setup --token <token>"),
                "code": "TRY_LATER",
            }), 429
        created = accounts.create_unclaimed(
            name=_text(body.get("name"), 255), platform=_text(body.get("platform"), 64),
            cli_version=_text(body.get("cli_version"), 32), agent=_text(body.get("agent"), 64),
        )
    except Exception:
        logger.exception("[Laptop] could not create an unclaimed org")
        return jsonify({"error": "Could not create a workspace."}), 500
    return jsonify(created), 201


@laptop_cli_bp.route("/claim-link", methods=["POST"])
@limiter.limit("10 per hour", key_func=_install_key)
def new_claim_link():
    """A fresh claim link for this laptop's unclaimed workspace (`aurora claim`).

    Not behind require_install: a workspace past its time answers nothing else,
    and claiming it is how it starts answering again.
    """
    install = store.resolve_token(_bearer())
    if install is None:
        return jsonify({"error": "Unknown or revoked laptop token.", "code": "UNAUTHORIZED"}), 401
    try:
        link = accounts.new_claim_link(install.org_id)
    except Exception:
        logger.exception("[Laptop] could not make a claim link")
        return jsonify({"error": "Could not make a claim link."}), 500
    if link is None:
        return jsonify({
            "error": "This laptop's workspace already belongs to an account. There is nothing to claim.",
            "code": "NOT_UNCLAIMED",
        }), 409
    return jsonify(link)


@laptop_cli_bp.route("/poll", methods=["POST"])
@limiter.limit("900 per minute", key_func=_install_key)
@require_install
def poll(install):
    """Take results in, hand the next commands out. This is the laptop's heartbeat."""
    body = _body()
    results = body.get("results")
    for result in results[:16] if isinstance(results, list) else []:
        if not channel.post_result(install.id, result):
            logger.info("[Laptop] dropped a result that was not this laptop's to give")
    if channel.mark_live(install.id):
        store.touch(install.id)
        # The laptop just connected: a mapping asked for at setup can start now.
        onboarding.on_connected(install)
    return jsonify({
        "commands": channel.next_commands(install.id),
        "poll_ms": channel.poll_interval_ms(install.id),
    })


@laptop_cli_bp.route("/inventory", methods=["PUT"])
@limiter.limit("30 per hour", key_func=_install_key)
@require_install
def put_inventory(install):
    """Store what the laptop found on the machine, and start mapping if it gained reach."""
    inventory = request.get_json(silent=True)
    if not isinstance(inventory, dict):
        return jsonify({"error": "The inventory must be a JSON object."}), 400
    with store.org_cursor(install.user_id, install.org_id) as cur:
        saved = store.save_inventory(cur, install.id, inventory)
    if not saved:
        return jsonify({"error": "The inventory is too large."}), 413
    store._resolve_cache.clear()
    started = onboarding.after_inventory(install, install.inventory, inventory)
    return jsonify({"ok": True, "mapping_started": started})


@laptop_cli_bp.route("/findings", methods=["GET"])
@limiter.limit("240 per hour", key_func=_install_key)
@require_install
def get_findings(install):
    """Finished investigations this laptop has not shown yet."""
    try:
        return jsonify({
            "findings": findings.pending(install),
            # Lets the CLI stop reminding about a claim that has been made.
            "claimed": not accounts.claim_state(install.org_id).unclaimed,
        })
    except Exception:
        logger.exception("[Laptop] could not read findings for an install")
        return jsonify({"error": "Could not read findings."}), 500


@laptop_cli_bp.route("/findings/ack", methods=["POST"])
@limiter.limit("240 per hour", key_func=_install_key)
@require_install
def ack_findings(install):
    body = _body()
    ids = body.get("ids")
    try:
        count = findings.acknowledge(install, ids if isinstance(ids, list) else [])
    except Exception:
        logger.exception("[Laptop] could not acknowledge findings for an install")
        return jsonify({"error": "Could not record that."}), 500
    return jsonify({"acknowledged": count})


def _check_counts(install) -> dict:
    counts = {"watching": 0, "failing": 0}
    with store.org_cursor(install.user_id, install.org_id) as cur:
        cur.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE last_status = 'fail') "
            "FROM detection_checks WHERE org_id = %s AND state <> 'retired'",
            (install.org_id,),
        )
        row = cur.fetchone()
        if row:
            counts = {"watching": row[0], "failing": row[1]}
    return counts


@laptop_cli_bp.route("/status", methods=["GET"])
@limiter.limit("120 per hour", key_func=_install_key)
@require_install
def status(install):
    """What the CLI prints for `aurora status`."""
    state = accounts.claim_state(install.org_id)
    try:
        # Checks are legacy Monitoring's. On any other version there is no count to report.
        checks = _check_counts(install) if monitoring_version() == MONITORING_LEGACY else None
    except Exception:
        logger.debug("[Laptop] could not count checks for status", exc_info=True)
        checks = None
    try:
        # Whose it is, said to the laptop: a claim nobody at the laptop made must show here.
        belongs = accounts.belongs_to(install)
    except Exception:
        logger.debug("[Laptop] could not read where a laptop belongs for status", exc_info=True)
        belongs = {"org": "", "owner": ""}
    return jsonify({
        "install_id": install.id,
        "name": install.name,
        "claimed": not state.unclaimed,
        "org": belongs["org"],
        "owner": "" if state.unclaimed else belongs["owner"],
        "shared": install.shared,
        "claim_expires_at": state.expires_at.isoformat() if state.unclaimed and state.expires_at else None,
        "checks": checks,
        "app_url": accounts.frontend_url(),
    })


@laptop_cli_bp.route("/install", methods=["DELETE"])
@limiter.limit("10 per hour", key_func=_install_key)
@require_install
def disconnect(install):
    """The laptop disconnects itself (aurora uninstall). Its token stops working."""
    try:
        store.revoke_self(install)
    except Exception:
        logger.exception("[Laptop] could not revoke an install on request")
        return jsonify({"error": "Could not disconnect."}), 500
    return jsonify({"ok": True})
