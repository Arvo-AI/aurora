"""Routing runs in Postgres. One row per alert investigation routing looked at."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Mapping

logger = logging.getLogger(__name__)

RECORD_DAYS = 90
RECORD_LIMIT = 500

_COLUMNS = (
    "session_id", "incident_id", "incident_class", "source", "severity",
    "plan_mode", "audit", "cheap_model", "strong_model", "baseline_model", "plan_reason",
    "handoff_reason", "gather_steps", "conclude_steps", "strong_tool_calls",
    "concluded_by", "verdict", "verdict_note", "final_report", "actual_cost", "baseline_cost",
)


def _connection():
    from utils.db.connection_pool import db_pool

    return db_pool.get_admin_connection()


def _with_rls(cursor, conn, user_id: str, log_prefix: str) -> str | None:
    from utils.auth.stateless_auth import set_rls_context

    return set_rls_context(cursor, conn, user_id, log_prefix=log_prefix)


def incident_features(user_id: str, incident_id: str | None) -> dict[str, Any]:
    """Source, severity and title of the incident this run investigates."""
    if not incident_id:
        return {}
    try:
        with _connection() as conn:
            cursor = conn.cursor()
            if not _with_rls(cursor, conn, user_id, "[ModelRouting:incident]"):
                return {}
            cursor.execute(
                "SELECT source_type, severity, alert_title, alert_service FROM incidents WHERE id = %s",
                (incident_id,),
            )
            row = cursor.fetchone()
    except Exception as exc:
        logger.warning("[ModelRouting] incident lookup failed: %s", exc)
        return {}
    if not row:
        return {}
    return {"source": row[0], "severity": row[1], "title": row[2], "service": row[3]}


def usage_watermark(user_id: str, session_id: str) -> int:
    """Highest usage row id of the session so far, so a run only counts its own calls."""
    try:
        with _connection() as conn:
            cursor = conn.cursor()
            if not _with_rls(cursor, conn, user_id, "[ModelRouting:watermark]"):
                return 0
            cursor.execute(
                "SELECT COALESCE(MAX(id), 0) FROM llm_usage_tracking WHERE session_id = %s",
                (session_id,),
            )
            return int(cursor.fetchone()[0] or 0)
    except Exception as exc:
        logger.warning("[ModelRouting] usage watermark failed: %s", exc)
        return 0


def run_usage(user_id: str, session_id: str, after_id: int) -> list[dict[str, Any]]:
    """The run's model calls, oldest first."""
    with _connection() as conn:
        cursor = conn.cursor()
        if not _with_rls(cursor, conn, user_id, "[ModelRouting:usage]"):
            return []
        cursor.execute(
            """
            SELECT COALESCE(request_metadata->>'routing_phase', request_type),
                   model_name, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, estimated_cost
              FROM llm_usage_tracking
             WHERE session_id = %s AND id > %s
               AND (request_metadata ? 'routing_phase' OR request_type = 'routing_verdict')
             ORDER BY id
            """,
            (session_id, after_id),
        )
        return [
            {
                "routing_phase": r[0], "model_name": r[1], "input_tokens": r[2],
                "output_tokens": r[3], "cache_read_tokens": r[4],
                "cache_write_tokens": r[5], "estimated_cost": float(r[6] or 0),
            }
            for r in cursor.fetchall()
        ]


def insert_run(user_id: str, row: Mapping[str, Any]) -> bool:
    try:
        with _connection() as conn:
            cursor = conn.cursor()
            org_id = _with_rls(cursor, conn, user_id, "[ModelRouting:insert]")
            if not org_id:
                return False
            names = ("org_id", "user_id", *_COLUMNS)
            values = [org_id, user_id, *(row.get(c) for c in _COLUMNS)]
            cursor.execute(
                f"INSERT INTO rca_routing_runs ({', '.join(names)}) "  # noqa: S608 - fixed column list
                f"VALUES ({', '.join(['%s'] * len(names))})",
                values,
            )
            conn.commit()
            return True
    except Exception as exc:
        logger.warning("[ModelRouting] could not record run: %s", exc)
        return False


def recent_runs(user_id: str) -> list[dict[str, Any]]:
    """The org's routing runs the policy reads, newest first."""
    try:
        with _connection() as conn:
            cursor = conn.cursor()
            org_id = _with_rls(cursor, conn, user_id, "[ModelRouting:recent]")
            if not org_id:
                return []
            cursor.execute(
                """
                SELECT cheap_model, incident_class, source, verdict, handoff_reason,
                       concluded_by, feedback
                  FROM rca_routing_runs
                 WHERE org_id = %s
                   AND created_at > NOW() - make_interval(days => %s)
                   AND cheap_model IS NOT NULL
                 ORDER BY created_at DESC, id DESC
                 LIMIT %s
                """,
                # The org filter is explicit: a superuser or BYPASSRLS login
                # skips the row-level policy.
                (org_id, RECORD_DAYS, RECORD_LIMIT),
            )
            keys = ("cheap_model", "incident_class", "source", "verdict", "handoff_reason", "concluded_by", "feedback")
            return [dict(zip(keys, r)) for r in cursor.fetchall()]
    except Exception as exc:
        logger.warning("[ModelRouting] could not read the record, planning without it: %s", exc)
        return []


_RUN_FIELDS = (
    "id", "session_id", "incident_id", "created_at", "incident_class", "source", "severity",
    "plan_mode", "audit", "cheap_model", "strong_model", "plan_reason", "handoff_reason",
    "gather_steps", "conclude_steps", "strong_tool_calls", "concluded_by", "verdict",
    "verdict_note", "actual_cost", "baseline_cost", "feedback", "baseline_model",
)

_TOTAL_FIELDS = (
    "runs", "routed_runs", "actual_cost", "baseline_cost",
    "reviewed", "confirmed", "refined", "overturned", "solo", "rescues",
)


def _run_dict(row) -> dict[str, Any]:
    out = dict(zip(_RUN_FIELDS, row))
    out["incident_id"] = str(out["incident_id"]) if out["incident_id"] else None
    out["created_at"] = out["created_at"].isoformat() if out["created_at"] else None
    out["actual_cost"] = float(out["actual_cost"] or 0)
    out["baseline_cost"] = float(out["baseline_cost"] or 0)
    return out


def org_runs(cursor, org_id: str, *, days: int, limit: int = RECORD_LIMIT) -> list[dict[str, Any]]:
    """An org's runs, newest first. The caller has set RLS; org_id is also filtered here."""
    cursor.execute(
        f"SELECT {', '.join(_RUN_FIELDS)} FROM rca_routing_runs "  # noqa: S608 - fixed column list
        "WHERE org_id = %s AND created_at > NOW() - make_interval(days => %s) "
        "ORDER BY created_at DESC, id DESC LIMIT %s",
        (org_id, days, limit),
    )
    return [_run_dict(r) for r in cursor.fetchall()]


def org_totals(cursor, org_id: str, *, days: int) -> dict[str, Any]:
    """Counts and cost of every run in the period. ``org_runs`` stops at a row limit; this does not."""
    from .record import FAILED_HANDOFFS

    cursor.execute(
        """
        SELECT COUNT(*),
               COUNT(cheap_model),
               COALESCE(SUM(actual_cost), 0),
               COALESCE(SUM(baseline_cost), 0),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND verdict IS NOT NULL),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND verdict = 'confirmed'),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND verdict = 'refined'),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND verdict = 'overturned'),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND concluded_by = 'cheap'),
               COUNT(*) FILTER (WHERE cheap_model IS NOT NULL AND handoff_reason = ANY(%s))
          FROM rca_routing_runs
         WHERE org_id = %s AND created_at > NOW() - make_interval(days => %s)
        """,
        (sorted(FAILED_HANDOFFS), org_id, days),
    )
    totals = dict(zip(_TOTAL_FIELDS, cursor.fetchone()))
    totals["actual_cost"] = float(totals["actual_cost"])
    totals["baseline_cost"] = float(totals["baseline_cost"])
    return totals


@contextmanager
def settings_lock(org_id: str):
    """Hold the org's routing settings for a read-check-write.

    Two saves at once would each read the stored settings, merge their own
    change and write, and the second write would drop the first one's change.
    The lock is per org and lasts until the block ends.
    """
    with _connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"model_routing:{org_id}",))
        try:
            yield
        finally:
            conn.rollback()


def incident_run(cursor, org_id: str, incident_id: str) -> dict[str, Any] | None:
    cursor.execute(
        f"SELECT {', '.join(_RUN_FIELDS)} FROM rca_routing_runs "  # noqa: S608 - fixed column list
        "WHERE org_id = %s AND incident_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
        (org_id, incident_id),
    )
    row = cursor.fetchone()
    return _run_dict(row) if row else None


def set_feedback(cursor, org_id: str, run_id: int, feedback: str | None, user_id: str) -> bool:
    cursor.execute(
        "UPDATE rca_routing_runs SET feedback = %s, feedback_by = %s, feedback_at = NOW() "
        "WHERE id = %s AND org_id = %s",
        (feedback, user_id if feedback else None, run_id, org_id),
    )
    return cursor.rowcount == 1


def unrouted_rca_usage(cursor, org_id: str, *, days: int, limit: int = 50_000) -> list[dict[str, Any]]:
    """Agent calls of incident investigations that ran without routing, oldest first per session."""
    cursor.execute(
        """
        SELECT u.session_id, u.model_name, u.input_tokens, u.output_tokens,
               u.cache_read_tokens, u.cache_write_tokens, u.estimated_cost
          FROM llm_usage_tracking u
          JOIN incidents i
            ON i.aurora_chat_session_id::text = u.session_id AND i.org_id = u.org_id
         WHERE u.org_id = %s
           AND u.timestamp > NOW() - make_interval(days => %s)
           AND u.request_type = 'agent_workflow'
           AND NOT (COALESCE(u.request_metadata, '{}'::jsonb) ? 'routing_phase')
         ORDER BY u.session_id, u.id
         LIMIT %s
        """,
        (org_id, days, limit),
    )
    keys = ("session_id", "model_name", "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_write_tokens", "estimated_cost")
    return [dict(zip(keys, r)) for r in cursor.fetchall()]
