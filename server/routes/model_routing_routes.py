"""Model routing: settings, savings, the learned record, and feedback on a run."""

import logging
import os
import re

from flask import Blueprint, jsonify, request

from chat.backend.agent.routing import report, store
from chat.backend.agent.routing.config import (
    ORG_PREFERENCE_KEY, apply_overrides, load_settings, settings_from_env,
)
from chat.backend.agent.routing.record import FEEDBACK_RIGHT, FEEDBACK_WRONG
from chat.backend.agent.routing.tiers import _FAMILY_DEFAULTS, _family_for, resolve_tiers
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context, store_org_preference
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

model_routing_bp = Blueprint("model_routing", __name__, url_prefix="/api/model-routing")
_LOG_PREFIX = "[ModelRouting:api]"
_MODEL_ID = re.compile(r"^[A-Za-z0-9._:/-]{3,200}$")
_SEVERITIES = {"critical", "high", "medium", "low", "info", "unknown"}


def _configured_model() -> str:
    from chat.backend.agent.llm import ModelConfig

    return ModelConfig.RCA_MODEL


def selectable_models() -> list[str]:
    """Models an org may route between: the provider's defaults plus whatever
    the operator named in the environment. An org cannot name a model the
    operator did not make available."""
    env = settings_from_env()
    family = _family_for(os.getenv("LLM_PROVIDER_MODE") or "", _configured_model())
    strong, cheap = _FAMILY_DEFAULTS.get(family or "", ("", ()))
    names = [_configured_model(), os.getenv("MAIN_MODEL") or "", strong, *cheap, env.strong_model, *env.cheap_models]
    seen: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.append(name)
    return seen


def _input_price(model: str) -> float | None:
    from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker

    row = LLMUsageTracker.MODEL_PRICING.get(model)
    return float(row["input"]) if row else None


def org_strong_models(models: list[str]) -> list[str]:
    """Strong models an org may pick for itself.

    The operator pays for the tokens, so an org cannot move its RCAs onto a
    model that costs more than the ones the operator put RCA on (``RCA_MODEL``
    and ``MODEL_ROUTING_STRONG_MODEL``). A model with no known price is
    treated as costing more.
    """
    operator = [m for m in (_configured_model(), settings_from_env().strong_model) if m]
    price = _input_price
    known = [p for p in map(price, operator) if p is not None]
    ceiling = max(known) if known else None
    allowed = []
    for model in models:
        cost = price(model)
        if model in operator or (cost is not None and ceiling is not None and cost <= ceiling):
            allowed.append(model)
    return allowed


def _check_bool(value, key, allowed_models):
    return (None if isinstance(value, bool) else f"{key} must be true or false"), value


def _check_strong_model(value, key, allowed_models):
    if value in ("", None):
        return None, ""
    if not isinstance(value, str) or value not in allowed_models:
        return "strongModel is not a model this install offers", value
    if value not in org_strong_models(allowed_models):
        return "strongModel costs more than the model this install runs RCA on; the operator sets it", value
    return None, value


def _check_cheap_models(value, key, allowed_models):
    if not isinstance(value, list) or len(value) > 5:
        return "cheapModels must be a list of at most 5 models", value
    ok = all(isinstance(m, str) and _MODEL_ID.match(m) and m in allowed_models for m in value)
    return (None if ok else "cheapModels contains a model this install does not offer"), value


def _check_severities(value, key, allowed_models):
    ok = isinstance(value, list) and all(isinstance(s, str) and s in _SEVERITIES for s in value)
    return (None if ok else "strongConclusionSeverities has an unknown severity"), value


def _check_audit_rate(value, key, allowed_models):
    ok = not isinstance(value, bool) and isinstance(value, (int, float)) and 0.05 <= value <= 1
    return (None if ok else "auditRate must be between 0.05 and 1"), (float(value) if ok else value)


_SETTING_CHECKS = {
    "enabled": _check_bool,
    "allowCheapSolo": _check_bool,
    "strongModel": _check_strong_model,
    "cheapModels": _check_cheap_models,
    "strongConclusionSeverities": _check_severities,
    "auditRate": _check_audit_rate,
}


def validate_settings(body, allowed_models: list[str]) -> tuple[dict | None, str | None]:
    """Clean settings payload, or an error message."""
    if not isinstance(body, dict):
        return None, "Expected a JSON object"
    unknown = set(body) - set(_SETTING_CHECKS)
    if unknown:
        return None, f"Unknown setting: {sorted(unknown)[0]}"
    clean: dict = {}
    for key, value in body.items():
        error, cleaned = _SETTING_CHECKS[key](value, key, allowed_models)
        if error:
            return None, error
        clean[key] = cleaned
    return clean, None


def _overview(user_id: str, org_id: str, days: int) -> dict:
    settings = load_settings(org_id)
    tiers = resolve_tiers(settings, configured_model=_configured_model())
    with db_pool.get_user_connection() as conn:
        cursor = conn.cursor()
        set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
        runs = store.org_runs(cursor, org_id, days=days)
        totals = store.org_totals(cursor, org_id, days=days)
        unrouted = store.unrouted_rca_usage(cursor, org_id, days=days) if tiers.available else []
    projection = None
    if unrouted:
        from chat.backend.agent.routing.savings import project_routing

        estimate = project_routing(unrouted, strong_model=tiers.strong, cheap_model=tiers.cheap[0])
        projection = {
            "investigations": estimate.investigations,
            "actualCost": estimate.actual,
            "routedCost": estimate.routed,
        }
    return {
        "settings": settings.to_public_dict(),
        "tiers": {
            "strong": tiers.strong,
            "cheap": list(tiers.cheap),
            "available": tiers.available,
            "unavailableReason": tiers.unavailable_reason,
        },
        "selectableModels": selectable_models(),
        "selectableStrongModels": org_strong_models(selectable_models()),
        # What RCA runs on with routing off. Savings are measured against it.
        "baselineModel": _configured_model(),
        "days": days,
        "summary": report.summarize(totals),
        # Past investigations that ran without routing, repriced as if routed.
        "projection": projection,
        "learned": report.learned(
            runs,
            allow_solo=settings.allow_cheap_solo,
            strong_severities=settings.strong_conclusion_severities,
        ),
        "recentRuns": [report.public_run(r) for r in runs[:20]],
    }


@model_routing_bp.route("", methods=["GET"])
@require_permission("llm_usage", "read")
def get_model_routing(user_id):
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization"}), 400
    try:
        days = max(1, min(90, int(request.args.get("days", 30))))
    except ValueError:
        days = 30
    try:
        return jsonify(_overview(user_id, org_id, days)), 200
    except Exception as exc:
        logger.error("%s overview failed: %s", _LOG_PREFIX, exc, exc_info=True)
        return jsonify({"error": "Failed to load model routing"}), 500


@model_routing_bp.route("/settings", methods=["PUT"])
@require_permission("llm_config", "write")
def put_model_routing_settings(user_id):
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization"}), 400
    if settings_from_env().locked:
        return jsonify({"error": "Model routing is set by the operator of this install"}), 403
    clean, error = validate_settings(request.get_json(silent=True), selectable_models())
    if error:
        return jsonify({"error": error}), 400
    try:
        from utils.auth.stateless_auth import get_org_preference

        with store.settings_lock(org_id):
            current = get_org_preference(org_id, ORG_PREFERENCE_KEY, strict=True) or {}
            merged = {**(current if isinstance(current, dict) else {}), **clean}
            candidate = apply_overrides(settings_from_env(), merged)
            if candidate.enabled:
                tiers = resolve_tiers(candidate, configured_model=_configured_model())
                if not tiers.available:
                    return jsonify({"error": tiers.unavailable_reason}), 400
            store_org_preference(org_id, ORG_PREFERENCE_KEY, merged, strict=True)
        logger.info("%s settings updated org=%s by=%s keys=%s", _LOG_PREFIX, sanitize(org_id), sanitize(user_id), sorted(clean))
        return jsonify({"settings": candidate.to_public_dict()}), 200
    except Exception as exc:
        logger.error("%s settings update failed: %s", _LOG_PREFIX, exc, exc_info=True)
        return jsonify({"error": "Failed to save settings"}), 500


@model_routing_bp.route("/incidents/<incident_id>", methods=["GET"])
@require_permission("incidents", "read")
def get_incident_routing(user_id, incident_id):
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization"}), 400
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", incident_id):
        return jsonify({"error": "Invalid incident id"}), 400
    try:
        with db_pool.get_user_connection() as conn:
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
            run = store.incident_run(cursor, org_id, incident_id)
        return jsonify({"run": report.public_run(run) if run else None}), 200
    except Exception as exc:
        logger.error("%s incident lookup failed: %s", _LOG_PREFIX, exc, exc_info=True)
        return jsonify({"error": "Failed to load routing for this incident"}), 500


@model_routing_bp.route("/runs/<int:run_id>/feedback", methods=["POST"])
@require_permission("incidents", "write")
def post_run_feedback(user_id, run_id):
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": "No organization"}), 400
    body = request.get_json(silent=True)
    feedback = body.get("feedback") if isinstance(body, dict) else "invalid"
    if feedback not in (FEEDBACK_RIGHT, FEEDBACK_WRONG, None):
        return jsonify({"error": "feedback must be 'right', 'wrong' or null"}), 400
    try:
        with db_pool.get_user_connection() as conn:
            cursor = conn.cursor()
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=_LOG_PREFIX)
            updated = store.set_feedback(cursor, org_id, run_id, feedback, user_id)
            conn.commit()
        if not updated:
            return jsonify({"error": "Not found"}), 404
        return jsonify({"feedback": feedback}), 200
    except Exception as exc:
        logger.error("%s feedback failed: %s", _LOG_PREFIX, exc, exc_info=True)
        return jsonify({"error": "Failed to save feedback"}), 500
