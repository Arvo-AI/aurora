"""The Monitoring page's view of detection memory: what Aurora watches, why, and its record.

Checks are created and revised only by Aurora
(chat/backend/agent/tools/detection_check_tool.py), where the command is
validated and gated; a second path for that here would have to repeat all of
it. So creating one from the page is a request, in a sentence, that Aurora
writes it (services/detection/requests.py). Deleting a check, ranking it,
trusting it or running it now needs none of that, so an editor can do those
from the page.

The list only reads. What keeps it current runs on the scheduler
(services/detection/runner.py): a new check gets its title there, and a look
into a question that ended without an answer is closed there.
"""
import logging

from flask import jsonify, request

from services.detection import chat_intake_enabled, chat_memory, chat_signals, checks_enabled, deletions, describe
from services.detection import questions as monitor_questions
from services.detection import requests as monitor_requests
from services.detection.ownership import resume_check
from services.detection.store import (
    MAX_ACTIVE_CHECKS_PER_ORG,
    PRIORITIES,
    _release_claim,
    claim_for_run_now,
    history_for_page,
    list_checks,
    retire_check_by_id,
    set_priority,
    vouch_check,
)
from utils.auth.enforcer import enforce_with_reload
from utils.auth.rbac_decorators import require_permission
from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.connection_pool import db_pool
from utils.validation import is_valid_uuid

from . import detection_bp

logger = logging.getLogger(__name__)

_ERR_INTERNAL = "Internal server error"
_ERR_LEVEL = "level must be one of: off, listen, sure, free"
_ERR_NO_ORG = "No organization"
_ERR_NOT_FOUND = "Check not found"
_ERR_PRIORITY = "priority must be one of: " + ", ".join(PRIORITIES)
_DELETED_FROM_PAGE = "Deleted from the Monitoring page."
_ERR_OFF = "Monitoring is turned off on this install"
_ERR_RATE = "Too many background runs were started in the last few minutes. Try again shortly."
_ERR_REQUEST = "Say what to watch in %d to %d characters" % (
    monitor_requests.MIN_REQUEST_CHARS, monitor_requests.MAX_REQUEST_CHARS)


@detection_bp.route("/status", methods=["GET"])
@require_permission("detection_checks", "read")
def get_status(user_id):
    """Whether the feature is on for this install. The sidebar hides the page when it is not."""
    return jsonify({"enabled": checks_enabled()})


@detection_bp.route("/checks", methods=["GET"])
@require_permission("detection_checks", "read")
def get_checks(user_id):
    if not checks_enabled():
        return jsonify({"enabled": False, "checks": [], "questions": [], "can_edit": False,
                        "describing": False, "requests": []})
    include_retired = request.args.get("include_retired", "").lower() == "true"
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            # Pinned to the org RBAC just authorized: resolving it again from the
            # user could return a different one while a reassignment propagates.
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:list]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            checks = list_checks(cur, org_id, include_retired=include_retired)
            # A check with no title yet is shown with what it has. The scheduler
            # writes it (runner.run_due_checks); this only says one is on its way.
            describing = any(
                c["title"] is None and c["state"] != "retired" for c in checks
            ) and describe.pending(cur, org_id)
            # Standing questions Aurora answers by looking.
            asking = monitor_questions.list_for_page(cur, org_id)
            # Monitors people asked for here that are still being written, or were not.
            asked = monitor_requests.recent(cur, org_id)
    except Exception:
        logger.exception("[Detection] Failed to list checks")
        return jsonify({"error": _ERR_INTERNAL}), 500
    can_edit = enforce_with_reload(user_id, org_id, "detection_checks", "write")
    if not can_edit:
        # What a command printed can be more than a viewer may see elsewhere
        # (a ConfigMap read by someone with connector access, for instance).
        for check in checks:
            check.pop("last_observed", None)
        # The same goes for what a look read to answer a question.
        for question in asking:
            question["evidence"] = None
    return jsonify({
        "enabled": True, "checks": checks, "questions": asking, "can_edit": can_edit,
        "describing": describing, "requests": asked,
    })


@detection_bp.route("/checks/<check_id>/history", methods=["GET"])
@require_permission("detection_checks", "read")
def check_history(user_id, check_id):
    """A monitor's recent runs and fires, for its own page: what each run found, and why one failed."""
    if not checks_enabled() or not is_valid_uuid(check_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:history]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            history = history_for_page(cur, org_id, check_id)
    except Exception:
        logger.exception("[Detection] Failed to read a check's history")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if history is None:
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    if not enforce_with_reload(user_id, org_id, "detection_checks", "write"):
        # As in the list: what a command printed, and the error it gave, can be
        # more than a viewer may see elsewhere.
        for run in history["runs"]:
            run.pop("observed", None)
            run.pop("detail", None)
        for fire in history["fires"]:
            fire.pop("observed", None)
    return jsonify(history)


@detection_bp.route("/questions/<question_id>/history", methods=["GET"])
@require_permission("detection_checks", "read")
def question_history(user_id, question_id):
    """A question's past answers, for its own page."""
    if not checks_enabled() or not is_valid_uuid(question_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:history]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            runs = monitor_questions.history_for_page(cur, org_id, question_id)
    except Exception:
        logger.exception("[Detection] Failed to read a question's history")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if runs is None:
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    if not enforce_with_reload(user_id, org_id, "detection_checks", "write"):
        # As in the list: what a look read to answer is not shown to a viewer.
        for run in runs:
            run["evidence"] = None
    return jsonify({"runs": runs})


@detection_bp.route("/checks/request", methods=["POST"])
@require_permission("detection_checks", "write")
def request_check(user_id):
    """Ask Aurora for a monitor in one sentence. It writes the check in the background."""
    if not checks_enabled():
        return jsonify({"error": _ERR_OFF}), 404
    body = request.get_json(silent=True)
    wanted = monitor_requests.clean(body.get("text") if isinstance(body, dict) else None)
    if not wanted:
        return jsonify({"error": _ERR_REQUEST}), 400
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": _ERR_NO_ORG}), 403
    try:
        session_id = monitor_requests.start(user_id, org_id, wanted)
    except ValueError as refused:
        if "Rate limited" in str(refused):
            return jsonify({"error": _ERR_RATE}), 429
        logger.exception("[Detection] Could not start a monitor request")
        return jsonify({"error": _ERR_INTERNAL}), 500
    except Exception:
        logger.exception("[Detection] Could not start a monitor request")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({"status": "writing", "id": session_id}), 202


@detection_bp.route("/checks/<check_id>/retire", methods=["POST"])
@require_permission("detection_checks", "write")
def retire(user_id, check_id):
    """Delete a check: it stops running and leaves the list.

    Its record is kept underneath. Deleting is not a ban: Aurora's memory is
    told a person deleted it (deletions.note), and may write it again when it
    judges it is needed.
    """
    if not is_valid_uuid(check_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:retire]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            retired = retire_check_by_id(
                cur, org_id, check_id, reason or _DELETED_FROM_PAGE, retired_by=user_id,
            )
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to retire check")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if not retired:
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    deletions.note(
        user_id, "monitor", retired["title"] or retired["name"], name=retired["name"],
        system=retired["asset"], watched=retired["prediction"], reason=reason,
    )
    return jsonify({"status": "retired"})


@detection_bp.route("/checks/run", methods=["POST"])
@require_permission("detection_checks", "write")
def run_many(user_id):
    """Run checks now instead of waiting for their schedule: one (the cycle icon on its
    row) or every one the page is showing (the cycle icon beside "Last checked").

    The same run the scheduler would start: as the check's owner, through the
    worker, under the scheduler's own claim, with the same consequences when it
    fails. One that is paused, already running or gone is skipped, not an
    error: the rest still run.
    """
    if not checks_enabled():
        return jsonify({"error": _ERR_OFF}), 404
    body = request.get_json(silent=True)
    ids = body.get("ids") if isinstance(body, dict) else None
    if (not isinstance(ids, list) or not ids or len(ids) > MAX_ACTIVE_CHECKS_PER_ORG
            or not all(isinstance(i, str) and is_valid_uuid(i) for i in ids)):
        return jsonify({"error": "ids must be a list of 1 to %d check ids" % MAX_ACTIVE_CHECKS_PER_ORG}), 400
    wanted = list(dict.fromkeys(ids))
    try:
        claimed = []
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:run-many]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            for check_id in wanted:
                result = claim_for_run_now(cur, org_id, check_id)
                if isinstance(result, tuple):
                    claimed.append((check_id, result[0], result[1]))
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to start runs")
        return jsonify({"error": _ERR_INTERNAL}), 500
    queued = _dispatch_runs(org_id, user_id, claimed)
    if claimed and not queued:
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({"status": "queued", "queued": queued, "skipped": len(wanted) - len(queued)}), 202


def _dispatch_runs(org_id, user_id, claimed):
    """Send each claimed check to the worker. Returns the ids that were sent.

    When sending fails part-way, the checks not yet sent give their claims
    back (only if still the claim this request took) so a retry is not refused
    as already running. The ones sent keep theirs: a worker holds them.
    """
    from services.detection.runner import run_check

    sent = []
    try:
        for check_id, owner, claim in claimed:
            run_check.delay(check_id, org_id, owner, claim)
            sent.append(check_id)
    except Exception:
        logger.exception("[Detection] Failed to start runs")
        _release_unsent(user_id, org_id, [c for c in claimed if c[0] not in sent])
    return sent


def _release_unsent(user_id, org_id, unsent):
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[Detection:run-many]"):
                return
            for check_id, _owner, claim in unsent:
                _release_claim(cur, check_id, claim)
            conn.commit()
    except Exception:
        logger.exception("[Detection] Could not release claims of checks that were not started")


@detection_bp.route("/questions/run", methods=["POST"])
@require_permission("detection_checks", "write")
def run_questions(user_id):
    """Ask standing questions now instead of waiting for their schedule.

    Each one is an investigation: it takes minutes and costs a model run, so
    this is only ever started by a person: from a question's own row, or with
    the icon in the list's header, which asks every question in the list. One
    that is already being looked into, or is gone, is skipped, and so is one
    past the number of background runs a person may start at once.
    """
    if not checks_enabled():
        return jsonify({"error": _ERR_OFF}), 404
    body = request.get_json(silent=True)
    ids = body.get("ids") if isinstance(body, dict) else None
    if (not isinstance(ids, list) or not ids or len(ids) > monitor_questions.MAX_LIVE_PER_ORG
            or not all(isinstance(i, str) and is_valid_uuid(i) for i in ids)):
        return jsonify({"error": "ids must be a list of 1 to %d question ids"
                                 % monitor_questions.MAX_LIVE_PER_ORG}), 400
    org_id = get_org_id_from_request()
    if not org_id:
        return jsonify({"error": _ERR_NO_ORG}), 403
    wanted = list(dict.fromkeys(ids))
    try:
        queued = [qid for qid in wanted if monitor_questions.start_run(org_id, qid, user_id)]
    except Exception:
        logger.exception("[Detection] Failed to start looks into questions")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({"status": "queued", "queued": queued, "skipped": len(wanted) - len(queued)}), 202


@detection_bp.route("/questions/<question_id>/retire", methods=["POST"])
@require_permission("detection_checks", "write")
def retire_question(user_id, question_id):
    """Delete a standing question: Aurora stops asking it. Its past answers are kept."""
    if not is_valid_uuid(question_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:retire-question]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            retired = monitor_questions.retire(cur, org_id, question_id, user_id, reason)
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to retire a question")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if not retired:
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    deletions.note(
        user_id, "question", retired["title"] or retired["question"], watched=retired["question"], reason=reason,
    )
    return jsonify({"status": "retired"})


@detection_bp.route("/checks/<check_id>/priority", methods=["POST"])
@require_permission("detection_checks", "write")
def priority(user_id, check_id):
    """A person ranks a check. Aurora's own ranking no longer replaces it."""
    if not is_valid_uuid(check_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    body = request.get_json(silent=True)
    wanted = body.get("priority") if isinstance(body, dict) else None
    if not isinstance(wanted, str) or wanted not in PRIORITIES:
        return jsonify({"error": _ERR_PRIORITY}), 400
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:priority]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            changed = set_priority(cur, org_id, check_id, wanted, user_id)
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to set a check's priority")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if not changed:
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    return jsonify({"status": "ok", "priority": wanted})


@detection_bp.route("/checks/<check_id>/vouch", methods=["POST"])
@require_permission("detection_checks", "write")
def vouch(user_id, check_id):
    """A person decides this check may open an incident when it fails."""
    if not is_valid_uuid(check_id):
        return jsonify({"error": _ERR_NOT_FOUND}), 404
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:vouch]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            vouched = vouch_check(cur, org_id, check_id, user_id)
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to vouch for check")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if not vouched:
        # Not this org's, retired, or already trusted.
        return jsonify({"error": "Check not found or not waiting to be trusted"}), 404
    return jsonify({"status": "proven"})


@detection_bp.route("/checks/<check_id>/resume", methods=["POST"])
@require_permission("detection_checks", "write")
def resume(user_id, check_id):
    """Run a paused check again, as the person resuming it."""
    if not is_valid_uuid(check_id):
        return jsonify({"error": "Check not found"}), 404
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:resume]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            resumed = resume_check(cur, org_id, check_id, user_id)
            conn.commit()
    except Exception:
        logger.exception("[Detection] Failed to resume check")
        return jsonify({"error": _ERR_INTERNAL}), 500
    if not resumed:
        return jsonify({"error": "Check not found or not paused"}), 404
    return jsonify({"status": "resumed"})


def _slack_team_id(user_id: str):
    """The workspace this org's Slack is connected to, or None."""
    from utils.auth.stateless_auth import get_credentials_from_db

    try:
        return (get_credentials_from_db(user_id, "slack") or {}).get("team_id")
    except Exception:
        logger.exception("[Detection] Could not read the Slack workspace")
        return None


def _is_admin(user_id: str, org_id: str) -> bool:
    from utils.auth import ROLE_ADMIN
    from utils.auth.enforcer import get_user_roles_in_org

    return ROLE_ADMIN in get_user_roles_in_org(user_id, org_id)


@detection_bp.route("/reports", methods=["GET"])
@require_permission("detection_checks", "read")
def get_reports(user_id):
    """The slider, the channels Aurora is in with the level each ends up at, and what it noticed."""
    off = {"enabled": False, "reports": [], "channels": [],
           "can_set_level": False, "level": chat_signals.LEVEL_OFF}
    if not chat_intake_enabled():
        return jsonify(off)
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:reports]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            cur.execute(
                "SELECT 1 FROM slack_channels WHERE org_id = %s AND provider = 'slack' LIMIT 1", (org_id,),
            )
            if cur.fetchone() is None:
                # No Slack here: there is nothing to set and nothing to show.
                return jsonify(off)
            company = chat_signals.company_level(org_id)
            chat_memory.sync(cur, org_id)
            conn.commit()
            reports = chat_signals.list_reports(cur, org_id)
            channels = chat_signals.list_channels(cur, org_id, _slack_team_id(user_id), company)
    except Exception:
        logger.exception("[Detection] Failed to list chat reports")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({
        "enabled": True, "reports": reports, "channels": channels, "level": company,
        "can_set_level": _is_admin(user_id, org_id),
    })


@detection_bp.route("/chat-level", methods=["POST"])
@require_permission("detection_checks", "write")
def set_chat_level(user_id):
    """Move the slider: what Aurora does in every public channel. Admins only."""
    if not chat_intake_enabled():
        return jsonify({"error": "Reading chat is turned off on this install"}), 404
    body = request.get_json(silent=True)
    level = body.get("level") if isinstance(body, dict) else None
    if not isinstance(level, str) or level not in chat_signals.LEVELS:
        return jsonify({"error": _ERR_LEVEL}), 400
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(
                cur, conn, user_id, org_id=get_org_id_from_request(), log_prefix="[Detection:level]",
            )
            if not org_id:
                return jsonify({"error": _ERR_NO_ORG}), 403
            if not _is_admin(user_id, org_id):
                # Choosing that every channel is read is a decision for the org, not one editor.
                return jsonify({"error": "Only an admin can change this"}), 403
        if not chat_signals.set_company_level(org_id, level):
            return jsonify({"error": _ERR_INTERNAL}), 500
        if level != chat_signals.LEVEL_OFF:
            # So that "be quieter in #x", said to Aurora, has somewhere to be written.
            chat_memory.ensure_section(user_id, org_id)
    except Exception:
        logger.exception("[Detection] Failed to set the company chat level")
        return jsonify({"error": _ERR_INTERNAL}), 500
    return jsonify({"status": "ok", "level": level})
