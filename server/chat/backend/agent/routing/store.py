"""Routing runs in Postgres. One row per alert investigation routing looked at."""

from __future__ import annotations

import logging
from typing import Any, Mapping

logger = logging.getLogger(__name__)

RECORD_DAYS = 90
RECORD_LIMIT = 500

_COLUMNS = (
    "session_id", "incident_id", "incident_class", "source", "severity",
    "plan_mode", "audit", "cheap_model", "strong_model", "baseline_model", "plan_reason",
    "handoff_reason", "gather_steps", "conclude_steps", "strong_tool_calls",
    "concluded_by", "verdict", "verdict_note", "actual_cost", "baseline_cost",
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
