"""
Introspection Tools — self-audit capabilities for the internal agent.

These give the internal agent (web chat, Slack, background RCA, Actions) the
same incident / infra / actions / metrics visibility that MCP clients have.
Everything reads Postgres or the graph DB directly — no Flask HTTP round-trip.

Each tool is a thin query wrapped by ``@introspection_tool``, which removes the
boilerplate every tool would otherwise repeat: requiring a user context,
JSON-serializing the result, and turning failures into a clean ``{"error": …}``
payload. Shared DB access goes through the ``_cursor`` helper, which scopes RLS
to the caller's org and hands back the resolved ``org_id`` in one step.
"""

import functools
import json
import logging
import re
from contextlib import contextmanager
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from chat.backend.agent.utils.tool_call_history import (
    MAX_HISTORY_ENTRIES,
    OUTPUT_EXCERPT_MAX_CHARS,
    TERMINAL_STATUSES,
    history_from_step_rows,
)
from utils.metrics_periods import period_to_interval
from utils.query_helpers import clamp, duration_ms, fetch_dicts, iso_utc
from utils.validation import is_valid_uuid
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from utils.text.text_utils import truncate

logger = logging.getLogger(__name__)

_LOG_PREFIX = "[IntrospectionTools]"


# ---------------------------------------------------------------------------
# Shared infrastructure
# ---------------------------------------------------------------------------

class IntrospectionError(Exception):
    """Raised inside a tool to return a clean, user-facing error message."""


def introspection_tool(fn: Callable[..., Any]) -> Callable[..., str]:
    """Wrap a tool so it only has to contain its query logic.

    Responsibilities lifted out of every tool:
      * require an agent ``user_id`` (injected by ``with_user_context``),
      * serialize the returned dict/list to JSON,
      * surface ``IntrospectionError`` as ``{"error": message}``,
      * log and mask any unexpected exception.

    Wrapped tools take ``user_id`` as a keyword arg and return a plain dict.
    """
    @functools.wraps(fn)
    def wrapper(*args, user_id: Optional[str] = None, **kwargs) -> str:
        if not user_id:
            return json.dumps({"error": "No user context available."})
        try:
            return json.dumps(fn(*args, user_id=user_id, **kwargs), default=str)
        except IntrospectionError as exc:
            return json.dumps({"error": str(exc)})
        except Exception:
            logger.exception("%s %s failed", _LOG_PREFIX, fn.__name__)
            return json.dumps({"error": f"Failed to run {fn.__name__}."})

    return wrapper


@contextmanager
def _cursor(user_id: str):
    """Yield ``(cursor, org_id)`` on a pooled connection with RLS scoped to the org."""
    with db_pool.get_connection() as conn:
        with conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG_PREFIX)
            if not org_id:
                raise IntrospectionError("No organization context.")
            yield cur, org_id


def _require_uuid(value: Optional[str], field: str = "id") -> str:
    """Validate that ``value`` is a UUID, or fail with a tool-facing error.

    Surfaces as an ``IntrospectionError`` (which the decorator turns into a clean
    payload) rather than the bare bool the shared predicate returns.
    """
    if not is_valid_uuid(value):
        raise IntrospectionError(f"A valid {field} UUID is required.")
    return value


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------

class ListIncidentsArgs(BaseModel):
    status: Optional[str] = Field(
        default=None,
        description=(
            "Filter by incident status: investigating (RCA running), analyzed (RCA finished), "
            "resolved (closed by a user), or merged. Omit to list every non-merged incident."
        ),
    )
    service: Optional[str] = Field(
        default=None,
        description="Only incidents on this service: part of the name, any case, matched against the "
                    "alert's service, the services it affected and its title.",
    )
    query: Optional[str] = Field(
        default=None,
        description="Only incidents whose title or summary contains this text (any case).",
    )
    limit: int = Field(default=20, description="Max incidents to return (1–100, default 20).")
    offset: int = Field(default=0, description="Paging offset (>= 0, default 0).")


# In an investigation a list of incidents is for finding the relevant one; its
# full report is one get_incident call away.
_BRIEF_SUMMARY_CHARS = 300
_BRIEF_TITLE_CHARS = 200
_SERVICE_LIST_CAP = 100


def _like(text: str) -> str:
    """``text`` as a LIKE pattern that matches it literally, anywhere."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _trims_on() -> bool:
    from chat.backend.agent.rca_switches import TRIMS, investigation_switch
    return investigation_switch(TRIMS)


def _clip_title(title: Optional[str]) -> Optional[str]:
    if not title or len(title) <= _BRIEF_TITLE_CHARS:
        return title
    return title[:_BRIEF_TITLE_CHARS].rstrip() + " …"


def _brief(summary: Optional[str]) -> Optional[str]:
    if not summary or len(summary) <= _BRIEF_SUMMARY_CHARS:
        return summary
    return summary[:_BRIEF_SUMMARY_CHARS].rstrip() + " … [cut; get_incident returns the full summary]"


@introspection_tool
def list_incidents(status=None, limit=20, offset=0, service=None, query=None, *, user_id, **_) -> dict:
    """List Aurora incidents, filtered by status, service or text, with pagination."""
    limit, offset = clamp(limit, 1, 100), max(0, int(offset))

    with _cursor(user_id) as (cur, org_id):
        where = "i.org_id = %s"
        params = [org_id]
        if status:
            where += " AND i.status = %s"
            params.append(status)
        else:
            # Hide merged by default unless caller explicitly filters for them
            where += " AND i.status != 'merged'"
        if service and str(service).strip():
            # Many alerts carry no service field, so the name is also looked for
            # in the services the incident affected and in its title.
            where += (" AND (i.alert_service ILIKE %s OR i.alert_title ILIKE %s"
                      " OR EXISTS (SELECT 1 FROM unnest(i.affected_services) AS s WHERE s ILIKE %s))")
            params += [_like(str(service).strip())] * 3
        if query and str(query).strip():
            where += " AND (i.alert_title ILIKE %s OR i.aurora_summary ILIKE %s)"
            params += [_like(str(query).strip())] * 2

        cur.execute(f"SELECT COUNT(*) FROM incidents i WHERE {where}", tuple(params))
        total = cur.fetchone()[0]
        cur.execute(
            f"""SELECT i.id, i.status, i.severity, i.alert_title, i.alert_service,
                       i.alert_environment, i.aurora_status, i.aurora_summary,
                       i.started_at, i.analyzed_at, i.resolved_at, i.source_type
                FROM incidents i WHERE {where}
                ORDER BY i.started_at DESC LIMIT %s OFFSET %s""",
            tuple(params + [limit, offset]),
        )
        rows = cur.fetchall()

    if _trims_on():
        return {
            "incidents": [
                {"id": str(r[0]), "status": r[1], "severity": r[2], "title": _clip_title(r[3]),
                 "service": r[4], "startedAt": iso_utc(r[8]), "summary": _brief(r[7])}
                for r in rows
            ],
            "total": total,
        }
    incidents = [
        {
            "id": str(r[0]), "status": r[1], "severity": r[2], "title": r[3],
            "service": r[4], "environment": r[5], "auroraStatus": r[6], "summary": r[7],
            "startedAt": iso_utc(r[8]), "analyzedAt": iso_utc(r[9]), "resolvedAt": iso_utc(r[10]),
            "sourceType": r[11],
        }
        for r in rows
    ]
    return {"incidents": incidents, "total": total}


class GetIncidentArgs(BaseModel):
    incident_id: str = Field(description="The UUID of the incident to retrieve.")


@introspection_tool
def get_incident(incident_id, *, user_id, **_) -> dict:
    """Get full incident details: summary, suggestions, and correlated alerts."""
    _require_uuid(incident_id, "incident_id")

    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            """SELECT id, status, severity, alert_title, alert_service, alert_environment,
                      aurora_status, aurora_summary, started_at, analyzed_at, resolved_at,
                      source_type, affected_services, correlated_alert_count
               FROM incidents WHERE id = %s AND org_id = %s""",
            (incident_id, org_id),
        )
        row = cur.fetchone()
        if not row:
            raise IntrospectionError("Incident not found.")

        incident = {
            "id": str(row[0]), "status": row[1], "severity": row[2], "title": row[3],
            "service": row[4], "environment": row[5], "auroraStatus": row[6], "summary": row[7],
            "startedAt": iso_utc(row[8]), "analyzedAt": iso_utc(row[9]), "resolvedAt": iso_utc(row[10]),
            "sourceType": row[11], "affectedServices": row[12] or [],
            "correlatedAlertCount": row[13] or 0,
        }

        cur.execute(
            """SELECT id, title, description, type, risk, command, created_at
               FROM incident_suggestions WHERE incident_id = %s ORDER BY created_at ASC""",
            (incident_id,),
        )
        incident["suggestions"] = [
            {
                "id": str(s[0]), "title": s[1], "description": s[2],
                "type": s[3] or "diagnostic", "risk": s[4] or "safe",
                "command": s[5], "createdAt": iso_utc(s[6]),
            }
            for s in cur.fetchall()
        ]

        cur.execute(
            """SELECT id, source_type, alert_title, alert_service, alert_severity,
                      correlation_score, received_at
               FROM incident_alerts WHERE incident_id = %s ORDER BY received_at ASC""",
            (incident_id,),
        )
        incident["correlatedAlerts"] = [
            {
                "id": str(a[0]), "sourceType": a[1], "title": a[2], "service": a[3],
                "severity": a[4], "correlationScore": a[5], "receivedAt": iso_utc(a[6]),
            }
            for a in cur.fetchall()
        ]

    return {"incident": incident}


class IncidentListAlertsArgs(BaseModel):
    incident_id: str = Field(
        description="The UUID of the incident whose correlated alerts to list.",
    )


@introspection_tool
def incident_list_alerts(incident_id, *, user_id, **_) -> dict:
    """List the alerts correlated to an incident with correlation details."""
    _require_uuid(incident_id, "incident_id")

    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            "SELECT 1 FROM incidents WHERE id = %s AND org_id = %s", (incident_id, org_id)
        )
        if not cur.fetchone():
            raise IntrospectionError("Incident not found.")

        cur.execute(
            """SELECT id, source_type, alert_title, alert_service, alert_severity,
                      correlation_strategy, correlation_score, correlation_details, received_at
               FROM incident_alerts WHERE incident_id = %s ORDER BY received_at ASC""",
            (incident_id,),
        )
        alerts = [
            {
                "id": str(r[0]), "sourceType": r[1], "title": r[2], "service": r[3],
                "severity": r[4], "correlationStrategy": r[5], "correlationScore": r[6],
                "correlationDetails": r[7] if isinstance(r[7], dict) else {},
                "receivedAt": iso_utc(r[8]),
            }
            for r in cur.fetchall()
        ]

    return {"alerts": alerts, "total": len(alerts)}


# ---------------------------------------------------------------------------
# Service dependency graph
# ---------------------------------------------------------------------------

class ListServicesArgs(BaseModel):
    resource_type: Optional[str] = Field(
        default=None, description="Filter by resource type (e.g. 'compute', 'database')."
    )
    provider: Optional[str] = Field(
        default=None, description="Filter by cloud provider (e.g. 'aws', 'gcp')."
    )
    name: Optional[str] = Field(
        default=None, description="Only services whose name contains this text (any case)."
    )


def _shown_services(user_id, services) -> list:
    """Of a user's services in the map, those a run of theirs may be shown.

    What the run may see of the map is the same here as in its prompt: a
    service reached through a connector the run may use in full, and found
    for the org the user is in now. The map keeps a service under the user
    whose discovery found it, and that user can have changed org since. A
    service written before the map recorded the org is shown; discovery adds
    the org the next time it finds it.
    """
    from services.graph.rca_context import usable_services

    return usable_services(user_id, _of_the_users_org(user_id, services))


def _of_the_users_org(user_id, services) -> list:
    from utils.auth.stateless_auth import get_org_id_for_user

    org_id = get_org_id_for_user(user_id, fresh=True)
    return [s for s in services if org_id and s.get("org_id") in (None, org_id)]


def _shown_nodes(user_id) -> list:
    from services.graph.memgraph_client import get_memgraph_client

    return _shown_services(user_id, get_memgraph_client().list_services(user_id))


def _shown_node(name, shown) -> dict:
    """The service called ``name`` among those shown, or an error saying there is none.

    Two services can share a name (one in AWS, one in a cluster): the one this
    run may see is the one meant. A Kubernetes Service is stored as
    ``svc/<name>`` and an investigation's context gives it as ``<name>``, so
    that is found too, after a service of exactly that name.
    """
    for wanted in (name, f"svc/{name}"):
        for service in shown:
            if service.get("name") == wanted:
                return service
    raise IntrospectionError(f"Service '{name}' not found in graph.")


@introspection_tool
def list_services(resource_type=None, provider=None, name=None, *, user_id, **_) -> dict:
    """List services in the infrastructure dependency graph."""
    from services.graph.memgraph_client import get_memgraph_client

    found = get_memgraph_client().list_services(user_id, resource_type=resource_type, provider=provider)
    from services.graph.rca_context import usable_services

    # In the user's org: the note below is about connector access only
    found = _of_the_users_org(user_id, found)
    services = usable_services(user_id, found)
    # Counted before the name filter: a count that followed it would spell out a hidden name, one letter per call
    hidden = len(found) - len(services)
    if name and str(name).strip():
        wanted = str(name).strip().lower()
        services = [s for s in services if wanted in str(s.get("name") or "").lower()]
    total = len(services)
    notes = []
    if total > _SERVICE_LIST_CAP and _trims_on():
        services = services[:_SERVICE_LIST_CAP]
        notes.append(f"First {_SERVICE_LIST_CAP} of {total}. Narrow with name, resource_type or provider.")
    if hidden:
        # Without this an empty list reads as an empty map
        notes.append(f"{hidden} more in the map are not listed: this run's access to their connector is limited.")
    return {"services": services, "total": total, **({"note": " ".join(notes)} if notes else {})}


class ServiceImpactArgs(BaseModel):
    name: str = Field(description="The service name exactly as it appears in the dependency graph.")


@introspection_tool
def service_impact(name, *, user_id, **_) -> dict:
    """Get a service's blast radius — the downstream services that depend on it."""
    if not name or not name.strip():
        raise IntrospectionError("Service name is required.")
    from services.graph.memgraph_client import get_memgraph_client

    shown = _shown_nodes(user_id)
    node = _shown_node(name.strip(), shown)
    names = {s.get("name") for s in shown}
    # By id: by name, the map could start from a namesake this run may not see
    radius = get_memgraph_client().get_impact_radius(user_id, node["id"])
    impact = {level: [n for n in listed if n in names] for level, listed in radius["impact"].items()}
    return {**radius, "service": name.strip(), "impact": impact, "total_affected": sum(map(len, impact.values()))}


class GraphGetServiceArgs(BaseModel):
    name: str = Field(description="The service name exactly as it appears in the dependency graph.")


@introspection_tool
def graph_get_service(name, *, user_id, **_) -> dict:
    """Get a service with its direct upstream and downstream dependencies."""
    if not name or not name.strip():
        raise IntrospectionError("Service name is required.")
    from services.graph.memgraph_client import get_memgraph_client

    shown = _shown_nodes(user_id)
    node = _shown_node(name.strip(), shown)
    service = get_memgraph_client().get_service(user_id, node["name"], service_id=node["id"])
    if not service:
        raise IntrospectionError(f"Service '{name}' not found in graph.")
    names = {s.get("name") for s in shown}
    for side in ("upstream", "downstream"):
        service[side] = [link for link in service.get(side) or [] if link.get("name") in names]
    return service


# ---------------------------------------------------------------------------
# Actions (automations)
# ---------------------------------------------------------------------------

class ListActionsArgs(BaseModel):
    pass


@introspection_tool
def list_actions(*, user_id, **_) -> dict:
    """List the org's Aurora actions (automations) with run counts and last status."""
    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            """SELECT a.id, a.name, a.description, a.trigger_type, a.mode, a.enabled,
                      a.created_at, a.updated_at, COUNT(r.id) AS run_count,
                      MAX(r.started_at) AS last_run_at,
                      (SELECT r2.status FROM action_runs r2 WHERE r2.action_id = a.id
                       ORDER BY r2.started_at DESC LIMIT 1) AS last_run_status
               FROM actions a
               LEFT JOIN action_runs r ON r.action_id = a.id
               WHERE a.org_id = %s
               GROUP BY a.id
               ORDER BY a.is_system DESC, a.created_at DESC""",
            (org_id,),
        )
        rows = fetch_dicts(cur)

    actions = [
        {
            "id": str(a["id"]), "name": a["name"], "description": a["description"],
            "triggerType": a["trigger_type"], "mode": a["mode"], "enabled": a["enabled"],
            "runCount": a["run_count"] or 0, "lastRunAt": iso_utc(a["last_run_at"]),
            "lastRunStatus": a["last_run_status"], "createdAt": iso_utc(a["created_at"]),
            "updatedAt": iso_utc(a["updated_at"]),
        }
        for a in rows
    ]
    return {"actions": actions, "total": len(actions)}


class ListActionRunsArgs(BaseModel):
    action_id: str = Field(description="The UUID of the action whose run history to list.")
    limit: int = Field(default=50, description="Max runs to return (1–200, default 50).")
    offset: int = Field(default=0, description="Paging offset (>= 0, default 0).")


@introspection_tool
def list_action_runs(action_id, limit=50, offset=0, *, user_id, **_) -> dict:
    """List an action's run history: status, timing, linked incident, and errors."""
    _require_uuid(action_id, "action_id")
    limit, offset = clamp(limit, 1, 200), max(0, int(offset))

    with _cursor(user_id) as (cur, org_id):
        # Verify the action belongs to this org before exposing run history
        cur.execute("SELECT 1 FROM actions WHERE id = %s AND org_id = %s", (action_id, org_id))
        if not cur.fetchone():
            raise IntrospectionError("Action not found.")

        cur.execute(
            """SELECT id, status, incident_id, chat_session_id, started_at, completed_at, error
               FROM action_runs WHERE action_id = %s
               ORDER BY started_at DESC LIMIT %s OFFSET %s""",
            (action_id, limit, offset),
        )
        rows = fetch_dicts(cur)

    runs = [
        {
            "id": str(r["id"]), "status": r["status"],
            "incidentId": str(r["incident_id"]) if r["incident_id"] else None,
            "chatSessionId": str(r["chat_session_id"]) if r["chat_session_id"] else None,
            "startedAt": iso_utc(r["started_at"]), "completedAt": iso_utc(r["completed_at"]),
            "durationMs": duration_ms(r["started_at"], r["completed_at"]), "error": r["error"],
        }
        for r in rows
    ]
    return {"runs": runs, "total": len(runs)}


class GetActionArgs(BaseModel):
    action_id: str = Field(description="The UUID of the action to retrieve.")


@introspection_tool
def get_action(action_id, *, user_id, **_) -> dict:
    """Get an action's full config plus its 20 most recent runs."""
    _require_uuid(action_id, "action_id")

    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            """SELECT id, name, description, instructions, trigger_type, trigger_config,
                      mode, enabled, is_system, system_key, created_at, updated_at
               FROM actions WHERE id = %s AND org_id = %s""",
            (action_id, org_id),
        )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        if not row:
            raise IntrospectionError("Action not found.")
        action = dict(zip(cols, row))

        cur.execute(
            """SELECT id, status, incident_id, chat_session_id, trigger_context,
                      started_at, completed_at, error
               FROM action_runs WHERE action_id = %s ORDER BY started_at DESC LIMIT 20""",
            (action_id,),
        )
        runs_raw = fetch_dicts(cur)

    action["id"] = str(action["id"])
    action["created_at"] = iso_utc(action.get("created_at"))
    action["updated_at"] = iso_utc(action.get("updated_at"))

    runs = [
        {
            "id": str(r["id"]), "status": r["status"],
            "incident_id": str(r["incident_id"]) if r.get("incident_id") else None,
            "started_at": iso_utc(r.get("started_at")), "completed_at": iso_utc(r.get("completed_at")),
            "duration_ms": duration_ms(r.get("started_at"), r.get("completed_at")),
            "error": r.get("error"),
        }
        for r in runs_raw
    ]
    return {"action": action, "recent_runs": runs}


# ---------------------------------------------------------------------------
# DORA / SRE metrics
# ---------------------------------------------------------------------------

# Resolve/analysis latency in seconds, reused across the metrics queries.
_MTTR_EPOCH = "EXTRACT(EPOCH FROM (COALESCE(resolved_at, analyzed_at) - started_at))"


class GetMetricsSummaryArgs(BaseModel):
    period: str = Field(
        default="30d", description="Time period: 7d, 30d, 90d, 180d, or 365d (default 30d)."
    )


@introspection_tool
def get_metrics_summary(period="30d", *, user_id, **_) -> dict:
    """Dashboard overview: incident counts, average MTTR/MTTS, and top services."""
    interval = period_to_interval(period)

    with _cursor(user_id) as (cur, _org):
        cur.execute(
            """SELECT
                   COUNT(*) FILTER (WHERE started_at >= NOW() - %s::interval) AS total,
                   COUNT(*) FILTER (
                       WHERE status IN ('investigating', 'analyzed')
                         AND aurora_status NOT IN ('complete', 'resolved')
                   ) AS active,
                   COUNT(*) FILTER (
                       WHERE status = 'resolved' AND resolved_at >= NOW() - %s::interval
                   ) AS resolved
               FROM incidents""",
            (interval, interval),
        )
        total, active, resolved = cur.fetchone()

        cur.execute(
            f"""SELECT AVG({_MTTR_EPOCH}) FROM incidents
                WHERE resolved_at IS NOT NULL AND status = 'resolved'
                  AND resolved_at >= NOW() - %s::interval""",
            (interval,),
        )
        avg_mttr = cur.fetchone()[0]

        cur.execute(
            """SELECT AVG(EXTRACT(EPOCH FROM (analyzed_at - started_at))) FROM incidents
               WHERE analyzed_at IS NOT NULL AND analyzed_at >= NOW() - %s::interval""",
            (interval,),
        )
        avg_mtts = cur.fetchone()[0]

        cur.execute(
            """SELECT alert_service, COUNT(*) AS cnt FROM incidents
               WHERE started_at >= NOW() - %s::interval
                 AND alert_service IS NOT NULL AND status != 'merged'
               GROUP BY alert_service ORDER BY cnt DESC LIMIT 10""",
            (interval,),
        )
        top_services = [{"service": r[0], "count": r[1]} for r in cur.fetchall()]

    return {
        "period": period,
        "totalIncidents": total or 0,
        "activeIncidents": active or 0,
        "resolvedIncidents": resolved or 0,
        "avgMttrSeconds": round(avg_mttr, 1) if avg_mttr else None,
        "avgMttsSeconds": round(avg_mtts, 1) if avg_mtts else None,
        "topServices": top_services,
    }


class GetMttrArgs(BaseModel):
    period: str = Field(default="30d", description="Time period: 7d, 30d, 90d, 180d, or 365d.")
    severity: Optional[str] = Field(
        default=None, description="Filter by severity (e.g. critical, high, medium, low)."
    )
    service: Optional[str] = Field(default=None, description="Filter by service name.")


@introspection_tool
def get_mttr(period="30d", severity=None, service=None, *, user_id, **_) -> dict:
    """Mean Time to Resolve with p50/p95, broken down by severity and trended daily."""
    where = ["resolved_at IS NOT NULL", "status = 'resolved'",
             "resolved_at >= NOW() - %s::interval"]
    params = [period_to_interval(period)]
    if severity:
        where.append("severity = %s")
        params.append(severity)
    if service:
        where.append("alert_service = %s")
        params.append(service)
    where_sql = " AND ".join(where)

    with _cursor(user_id) as (cur, _org):
        cur.execute(
            f"""SELECT COALESCE(severity, 'unknown') AS sev, COUNT(*) AS count,
                       AVG({_MTTR_EPOCH}) AS avg_mttr,
                       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {_MTTR_EPOCH}) AS p50,
                       PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY {_MTTR_EPOCH}) AS p95
                FROM incidents WHERE {where_sql}
                GROUP BY sev ORDER BY count DESC""",
            tuple(params),
        )
        by_severity = [
            {
                "severity": r[0], "count": r[1],
                "avgSeconds": round(r[2], 1) if r[2] else None,
                "p50Seconds": round(r[3], 1) if r[3] else None,
                "p95Seconds": round(r[4], 1) if r[4] else None,
            }
            for r in cur.fetchall()
        ]

        cur.execute(
            f"""SELECT date_trunc('day', COALESCE(resolved_at, analyzed_at))::date AS day,
                       AVG({_MTTR_EPOCH}) AS avg_mttr, COUNT(*) AS count
                FROM incidents WHERE {where_sql}
                GROUP BY day ORDER BY day ASC""",
            tuple(params),
        )
        trend = [
            {"date": str(r[0]), "avgSeconds": round(r[1], 1) if r[1] else None, "count": r[2]}
            for r in cur.fetchall()
        ]

    return {"bySeverity": by_severity, "trend": trend, "period": period}


class GetIncidentFrequencyArgs(BaseModel):
    period: str = Field(default="30d", description="Time period: 7d, 30d, 90d, 180d, or 365d.")
    group_by: str = Field(
        default="severity", description="Group results by: severity, service, or source_type."
    )


@introspection_tool
def get_incident_frequency(period="30d", group_by="severity", *, user_id, **_) -> dict:
    """Incident count over time, grouped by severity, service, or source type."""
    if group_by not in ("severity", "service", "source_type"):
        group_by = "severity"
    # Whitelisted above, so this column name is safe to interpolate.
    group_col = "alert_service" if group_by == "service" else group_by

    with _cursor(user_id) as (cur, _org):
        cur.execute(
            f"""SELECT date_trunc('day', started_at)::date AS day,
                       COALESCE({group_col}, 'unknown') AS group_value, COUNT(*) AS count
                FROM incidents
                WHERE started_at >= NOW() - %s::interval AND status != 'merged'
                GROUP BY day, group_value ORDER BY day ASC, count DESC""",
            (period_to_interval(period),),
        )
        data = [{"date": str(r[0]), "group": r[1], "count": r[2]} for r in cur.fetchall()]

    return {"data": data, "groupBy": group_by, "period": period}


class GetChangeFailureRateArgs(BaseModel):
    period: str = Field(default="30d", description="Time period: 7d, 30d, 90d, 180d, or 365d.")


@introspection_tool
def get_change_failure_rate(period="30d", *, user_id, **_) -> dict:
    """Percentage of deployments that caused an incident within a 4-hour window."""
    with _cursor(user_id) as (cur, _org):
        cur.execute(
            """WITH deploys AS (
                   SELECT id, service, received_at FROM jenkins_deployment_events
                   WHERE received_at >= NOW() - %s::interval
               ),
               deploy_failures AS (
                   SELECT DISTINCT d.id FROM deploys d
                   JOIN incidents i ON (
                       i.alert_service = d.service
                       AND i.started_at BETWEEN d.received_at
                           AND d.received_at + make_interval(hours => 4)
                       AND i.status != 'merged'
                   )
               )
               SELECT (SELECT COUNT(*) FROM deploys),
                      (SELECT COUNT(*) FROM deploy_failures)""",
            (period_to_interval(period),),
        )
        total, failures = cur.fetchone()

    total, failures = total or 0, failures or 0
    return {
        "period": period,
        "totalDeployments": total,
        "failureLinked": failures,
        "changeFailureRate": round(failures / total * 100, 2) if total else 0,
    }


# ---------------------------------------------------------------------------
# LLM usage / cost
# ---------------------------------------------------------------------------

class GetLlmUsageSummaryArgs(BaseModel):
    period: str = Field(default="30d", description="Time period: 7d, 30d, 90d, 180d, or 365d.")


@introspection_tool
def get_llm_usage_summary(period="30d", *, user_id, **_) -> dict:
    """Aggregate LLM token usage and estimated cost for the org."""
    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            """SELECT COALESCE(SUM(estimated_cost), 0), COALESCE(SUM(total_tokens), 0),
                      COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),
                      COUNT(*), COUNT(*) FILTER (WHERE error_message IS NOT NULL),
                      ROUND(AVG(response_time_ms) FILTER (WHERE response_time_ms IS NOT NULL)),
                      COUNT(DISTINCT model_name)
               FROM llm_usage_tracking
               WHERE org_id = %s AND timestamp >= NOW() - %s::interval""",
            (org_id, period_to_interval(period)),
        )
        cost, tokens, inp, outp, requests, errors, avg_ms, models = cur.fetchone()

    requests, errors = requests or 0, errors or 0
    return {
        "period": period,
        "totalCost": float(cost) if cost else 0.0,
        "totalTokens": tokens or 0,
        "inputTokens": inp or 0,
        "outputTokens": outp or 0,
        "totalRequests": requests,
        "errorCount": errors,
        "errorRate": round(errors / requests * 100, 1) if requests else 0,
        "avgResponseMs": int(avg_ms) if avg_ms else None,
        "modelsUsed": models or 0,
    }


# ---------------------------------------------------------------------------
# RCA findings
# ---------------------------------------------------------------------------

_AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class IncidentFindingsArgs(BaseModel):
    incident_id: str = Field(description="The UUID of the incident whose RCA findings to list.")


@introspection_tool
def incident_findings(incident_id, *, user_id, **_) -> dict:
    """List RCA sub-agent findings for an incident: role, status, tools, citations."""
    _require_uuid(incident_id, "incident_id")

    with _cursor(user_id) as (cur, _org):
        cur.execute(
            """SELECT agent_id, role_name, purpose, status, self_assessed_strength,
                      current_action, started_at, completed_at, tools_used, citations,
                      follow_ups_suggested, wave
               FROM rca_findings WHERE incident_id = %s ORDER BY started_at ASC""",
            (incident_id,),
        )
        rows = fetch_dicts(cur)

    findings = [
        {
            "agent_id": f["agent_id"], "role_name": f["role_name"], "purpose": f["purpose"],
            "status": f["status"], "wave": f.get("wave"),
            "self_assessed_strength": f.get("self_assessed_strength"),
            "current_action": f.get("current_action"),
            "started_at": iso_utc(f.get("started_at")), "completed_at": iso_utc(f.get("completed_at")),
            "tools_used": f.get("tools_used") or [], "citations": f.get("citations") or [],
            "follow_ups_suggested": f.get("follow_ups_suggested") or [],
        }
        for f in rows
    ]
    return {"findings": findings, "count": len(findings)}


class IncidentFindingDetailArgs(BaseModel):
    incident_id: str = Field(description="The UUID of the incident.")
    agent_id: str = Field(
        description="The sub-agent ID (alphanumeric/dash/underscore, max 64 chars)."
    )


@introspection_tool
def incident_finding_detail(incident_id, agent_id, *, user_id, **_) -> dict:
    """Get one sub-agent's full finding body plus its step-by-step tool history."""
    _require_uuid(incident_id, "incident_id")
    if not _AGENT_ID_RE.match(agent_id or ""):
        raise IntrospectionError("Invalid agent_id format.")

    with _cursor(user_id) as (cur, _org):
        cur.execute(
            "SELECT storage_uri, status, tool_call_history, user_id "
            "FROM rca_findings WHERE incident_id = %s AND agent_id = %s",
            (incident_id, agent_id),
        )
        row = cur.fetchone()
        if not row:
            raise IntrospectionError("Finding not found.")
        storage_uri, status, archived_history, originator_id = row

        # Prefer live steps; sub-agents in flight have no archived blob yet.
        # Escape LIKE metacharacters — agent IDs may contain underscores
        escaped_agent_id = agent_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        cur.execute(
            """SELECT tool_name, tool_input, LEFT(tool_output, %s) AS tool_output,
                      status, started_at, completed_at
               FROM execution_steps
               WHERE incident_id = %s AND session_id LIKE %s AND tool_name <> 'write_findings'
               ORDER BY step_index ASC LIMIT %s""",
            (OUTPUT_EXCERPT_MAX_CHARS + 1, incident_id, f"%::{escaped_agent_id}", MAX_HISTORY_ENTRIES),
        )
        step_rows = cur.fetchall()

    history = history_from_step_rows(step_rows)
    # Fall back to the archived JSONB once terminal (live steps may be pruned).
    if not history and status in TERMINAL_STATUSES:
        history = archived_history or []

    return {
        "agent_id": agent_id,
        "status": status,
        "body": _load_finding_body(storage_uri, originator_id or user_id, agent_id),
        "tool_call_history": history,
    }


def _load_finding_body(storage_uri, storage_user_id, agent_id) -> Optional[str]:
    """Download a finding's markdown body from object storage, if it exists."""
    if not storage_uri:
        return None
    try:
        from utils.storage.storage import get_storage_manager

        data = get_storage_manager(storage_user_id).download_bytes(storage_uri, storage_user_id)
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)
    except Exception:
        logger.warning("%s Could not fetch finding body for agent=%s", _LOG_PREFIX, agent_id)
        return None


# ---------------------------------------------------------------------------
# Postmortems
# ---------------------------------------------------------------------------

class PostmortemListArgs(BaseModel):
    limit: int = Field(default=50, description="Max postmortems to return (1–100, default 50).")
    offset: int = Field(default=0, description="Paging offset (>= 0, default 0).")


@introspection_tool
def postmortem_list(limit=50, offset=0, *, user_id, **_) -> dict:
    """List all postmortems for the org with incident titles and export URLs."""
    limit, offset = clamp(limit, 1, 100), max(0, int(offset))

    with _cursor(user_id) as (cur, org_id):
        cur.execute(
            """SELECT a.id, a.incident_id, a.created_at, a.updated_at, i.alert_title,
                      pe_confluence.external_url AS confluence_url,
                      pe_jira.external_url AS jira_url,
                      pe_notion.external_url AS notion_url
               FROM artifacts a
               LEFT JOIN incidents i ON a.incident_id = i.id
               LEFT JOIN postmortem_exports pe_confluence
                   ON pe_confluence.postmortem_id = a.id AND pe_confluence.destination = 'confluence'
               LEFT JOIN postmortem_exports pe_jira
                   ON pe_jira.postmortem_id = a.id AND pe_jira.destination = 'jira'
               LEFT JOIN postmortem_exports pe_notion
                   ON pe_notion.postmortem_id = a.id AND pe_notion.destination = 'notion'
               WHERE a.org_id = %s AND a.category = 'postmortem'
               ORDER BY a.created_at DESC LIMIT %s OFFSET %s""",
            (org_id, limit, offset),
        )
        rows = cur.fetchall()

    postmortems = [
        {
            "id": str(r[0]), "incident_id": str(r[1]), "incident_title": r[4],
            "generated_at": iso_utc(r[2]), "updated_at": iso_utc(r[3]),
            "confluence_url": r[5], "jira_url": r[6], "notion_url": r[7],
        }
        for r in rows
    ]
    return {"postmortems": postmortems, "count": len(postmortems)}


# ---------------------------------------------------------------------------
# Grafana alerts (webhook-ingested)
# ---------------------------------------------------------------------------

class GrafanaListAlertsArgs(BaseModel):
    state: Optional[str] = Field(
        default=None, description="Filter by alert state (e.g. 'alerting', 'ok', 'pending')."
    )
    limit: int = Field(default=50, description="Max alerts to return (1–100, default 50).")


@introspection_tool
def grafana_list_alerts(state=None, limit=50, *, user_id, **_) -> dict:
    """List Grafana alerts ingested via webhook, optionally filtered by state."""
    limit = clamp(limit, 1, 100)

    with _cursor(user_id) as (cur, org_id):
        where = "org_id = %s"
        params = [org_id]
        if state:
            where += " AND alert_state = %s"
            params.append(state)

        cur.execute(
            f"""SELECT id, alert_uid, alert_title, alert_state, rule_name,
                       rule_url, dashboard_url, received_at
                FROM grafana_alerts WHERE {where}
                ORDER BY received_at DESC LIMIT %s""",
            tuple(params + [limit]),
        )
        rows = cur.fetchall()

    alerts = [
        {
            "id": r[0], "alert_uid": r[1], "title": r[2], "state": r[3],
            "rule_name": r[4], "rule_url": r[5], "dashboard_url": r[6],
            "received_at": iso_utc(r[7]),
        }
        for r in rows
    ]
    return {"alerts": alerts, "count": len(alerts)}


# ---------------------------------------------------------------------------
# Chat history audit (same answers as Monitor → Chat history)
# ---------------------------------------------------------------------------
#
# Who may call these is the org's conversation-audit rule (``may_audit_chats``:
# admins, or admins and editors), checked when the tool list is built and
# again on every call. Arguments never change the scope: everything is the
# caller's org. Results come from the same functions as the page, so they are
# redacted the same way and exclude deleted chats.

GUEST_REFUSAL = "Tool-call history isn't available to guest users. Ask a member of the organization."
AUDIT_REFUSAL = (
    "Access to the organization's chat history isn't enabled for your role. "
    "An admin can change this under Organization settings → Access."
)
SHARED_CHANNEL_NOTE = (
    "This answer is visible to others (a shared channel or an incident), so other people's "
    "message text is left out. Open the links in Aurora to read the chats; a link only "
    "opens for people allowed to read that chat."
)
TRANSCRIPT_MESSAGES = 20          # most recent messages returned by get_conversation
TRANSCRIPT_TEXT_CHARS = 1500      # per message, after redaction
TRANSCRIPT_INPUT_CHARS = 300      # per failed tool call input
QUERY_WINDOW_RADIUS = 300         # chars shown on each side of a query occurrence
QUERY_MAX_HITS = 20               # occurrences returned per conversation
FULL_MESSAGE_CHARS = 12_000       # cap when reading one message in full
AUDIT_PAGE_MAX = 50


@contextmanager
def _audit_cursor(user_id: str):
    """``_cursor`` for the audit tools, refusing callers the org's rule doesn't allow."""
    from utils.auth.connector_access import pinned_roles
    from utils.auth.viewer_run import may_audit_chats

    # A Slack guest runs under the connector owner's id; say so plainly.
    if pinned_roles() is not None:
        raise IntrospectionError(GUEST_REFUSAL)
    with _cursor(user_id) as (cur, org_id):
        if not may_audit_chats(user_id, org_id):
            raise IntrospectionError(AUDIT_REFUSAL)
        yield cur, org_id


def _answer_is_private() -> bool:
    """True when this chat's answer is seen only by the person asking (web chat, Slack DM).

    Not in an incident's chat: its tool output shows in the incident timeline.
    """
    from services.monitor.chat_audit import private_answer_channel
    from utils.cloud.cloud_utils import get_state_context

    state = get_state_context()
    if state is None:
        return False  # unknown context: treat as shared
    return private_answer_channel(
        getattr(state, "trigger_metadata", None),
        # A state without the flag is not known to be interactive: treat as background.
        is_background=bool(getattr(state, "is_background", True)),
        incident_id=getattr(state, "incident_id", None),
    )


def _page(limit, offset) -> tuple[int, int, int]:
    """(per_page, page, effective offset) for the page-based list functions."""
    per_page = clamp(limit, 1, AUDIT_PAGE_MAX)
    page = max(0, int(offset or 0)) // per_page + 1
    return per_page, page, (page - 1) * per_page


def _audit_call(fn, cur, org_id, raw):
    from services.monitor.chat_audit import InvalidFilter, filter_error_message

    try:
        return fn(cur, org_id, raw)
    except InvalidFilter as exc:
        raise IntrospectionError(filter_error_message(exc)) from None


_PERIOD_FIELD = Field(default="7d", description="Time window ending now: 24h, 7d (default, 'last week'), 30d, or 90d.")
_SOURCE_FIELD = Field(
    default=None,
    description="Where the chat came from: web, slack, google_chat, teams, rca, action, scheduled, or background.",
)
_USER_FIELD = Field(default=None, description="A user id (from a previous result) to limit to that user's chats; aurora for runs Aurora started itself.")
_LIMIT_FIELD = Field(default=20, description="Max results (1–50, default 20).")
_OFFSET_FIELD = Field(default=0, description="Skip this many results, for the next page (rounded down to a multiple of limit).")


def _who(row: dict) -> dict:
    """Who did it. For a run Aurora started itself, also the account whose access it used."""
    from utils.run_identity import AURORA_ID, AURORA_NAME

    account = row["user"].get("email") or row["user"].get("name")
    if row.get("started_by_aurora"):
        return {"user": AURORA_NAME, "user_id": AURORA_ID, "ran_with_access_of": account}
    return {"user": account, "user_id": row["user"].get("id")}


class SearchToolCallsArgs(BaseModel):
    status: Optional[str] = Field(
        default="failed",
        description="failed (default), succeeded, running, or all.",
    )
    period: Optional[str] = _PERIOD_FIELD
    issue: Optional[str] = Field(
        default=None,
        description=(
            "Only failures of one kind: missing_permission, blocked_command, not_connected, "
            "timeout, unavailable, or other. Implies status=failed."
        ),
    )
    tool: Optional[str] = Field(default=None, description="Exact tool name, e.g. cloud_exec, terminal_exec.")
    source: Optional[str] = _SOURCE_FIELD
    user: Optional[str] = _USER_FIELD
    query: Optional[str] = Field(
        default=None, description="Free text matched against the tool name, its redacted command and its reason.",
    )
    limit: int = _LIMIT_FIELD
    offset: int = _OFFSET_FIELD


@introspection_tool
def search_tool_calls(
    status="failed", period="7d", issue=None, tool=None, source=None, user=None, query=None,
    limit=20, offset=0, *, user_id, **_,
) -> dict:
    """Tool calls Aurora made across the org, with status, issue type and reason."""
    from services.monitor.chat_audit import list_tool_calls

    per_page, page, start = _page(limit, offset)
    raw = {"status": status, "period": period, "issue": issue, "tool": tool, "source": source,
           "user": user, "q": query, "page": page, "per_page": per_page}
    private = _answer_is_private()
    with _audit_cursor(user_id) as (cur, org_id):
        result = _audit_call(list_tool_calls, cur, org_id, raw)
    calls = []
    for r in result["tool_calls"]:
        call = {
            "started_at": r["started_at"], "tool": r["tool_name"], "status": r["status"], "issue": r["category"],
            **_who(r),
            "source": r["source"], "link": r["link"],
        }
        # Commands, reasons and chat titles carry other people's words.
        if private:
            call.update(command=r["input"], reason=r["reason"], chat_title=r["chat_title"])
        calls.append(call)
    out = {
        "tool_calls": calls,
        "total_matching": result["total"],
        # With free text, only the most recent matches are searched: then the
        # total is a lower bound ("at least N").
        "total_is_lower_bound": bool(result.get("search_capped")),
        "offset": start,
        "status_counts": result["status_counts"],
        "failures_by_issue": [{"issue": c["category"], "calls": c["calls"], "chats": c["chats"]}
                              for c in result["issue_counts"]],
    }
    if not private:
        out["note"] = SHARED_CHANNEL_NOTE
    return out


class SearchConversationsArgs(BaseModel):
    period: Optional[str] = _PERIOD_FIELD
    source: Optional[str] = _SOURCE_FIELD
    status: Optional[str] = Field(default=None, description="completed, failed, or in_progress.")
    user: Optional[str] = _USER_FIELD
    issue: Optional[str] = Field(
        default=None,
        description=(
            "Only chats with a failed tool call of this kind: missing_permission, blocked_command, "
            "not_connected, timeout, unavailable, other, or any."
        ),
    )
    query: Optional[str] = Field(default=None, description="Full-text search over questions and Aurora's replies.")
    limit: int = _LIMIT_FIELD
    offset: int = _OFFSET_FIELD


@introspection_tool
def search_conversations(
    period="7d", source=None, status=None, user=None, issue=None, query=None,
    limit=20, offset=0, *, user_id, **_,
) -> dict:
    """Every chat in the org (all users and channels), newest activity first."""
    from services.monitor.chat_audit import ChatFilters, list_chats

    per_page, page, start = _page(limit, offset)
    raw = {"period": period, "source": source, "status": status, "user": user, "issue": issue,
           "q": query, "page": page, "per_page": per_page}
    private = _answer_is_private()
    with _audit_cursor(user_id) as (cur, org_id):
        result = _audit_call(lambda c, o, r: list_chats(c, o, ChatFilters.parse(r)), cur, org_id, raw)
    chats = []
    for c in result["chats"]:
        match = c.get("match")
        chats.append({
            "id": c["id"],
            **({"title": c["title"]} if private else {}),   # titles are users' first messages
            **_who(c),
            "source": c["source"], "status": c["status"],
            "started_at": c["created_at"], "updated_at": c["updated_at"],
            "messages": c["message_count"], "issues": c["issues"], "failed_tool_calls": c["failed_tool_calls"],
            # Snippets are other people's words: only where the answer stays private.
            "match": ({"sender": match["sender"], "text": match["text"]} if private else {"matched": True})
            if match else None,
            # exact: one message contains the phrase; all_words: the words appear somewhere.
            **({"match_type": c["match_type"]} if "match_type" in c else {}),
            "link": c["link"],
        })
    out = {"conversations": chats, "total_matching": result["total"],
           "total_is_lower_bound": bool(result.get("search_capped")), "offset": start,
           "failures_by_issue": [{"issue": c["category"], "calls": c["calls"], "chats": c["chats"]}
                                 for c in result["issue_counts"]]}
    if not private:
        out["note"] = SHARED_CHANNEL_NOTE
    return out


class GetConversationArgs(BaseModel):
    conversation_id: str = Field(description="The conversation id, from search_conversations or a link.")
    query: Optional[str] = Field(
        default=None,
        description=(
            "Exact text to look for. Returns every message containing it (within the first 20,000 "
            "characters of each of the latest 2,000 messages), with the redacted text around each "
            "occurrence. Use this to confirm and quote an exact sentence."
        ),
    )
    message_index: Optional[int] = Field(
        default=None, description="Read this one message in full (redacted, up to 12,000 characters).",
    )


def _query_hits(messages: list, query: str) -> list[dict]:
    """Redacted windows around every occurrence of ``query`` (already-redacted message text)."""
    from services.monitor.chat_audit import phrase_pattern

    words = re.findall(r"\w+", query or "")
    if not words:
        raise IntrospectionError("query needs at least one word.")
    pattern = phrase_pattern(" ".join(words))
    hits = []
    for m in messages:
        for found in pattern.finditer(m["text"]):
            start = max(0, found.start() - QUERY_WINDOW_RADIUS)
            end = min(len(m["text"]), found.end() + QUERY_WINDOW_RADIUS)
            hits.append({
                "message_index": m["id"], "from": "user" if m["sender"] == "user" else "aurora",
                "position": found.start(),
                "text": ("…" if start else "") + m["text"][start:end] + ("…" if end < len(m["text"]) else ""),
            })
            if len(hits) >= QUERY_MAX_HITS:
                return hits
    return hits


@introspection_tool
def get_conversation(conversation_id, query=None, message_index=None, *, user_id, **_) -> dict:
    """One chat's read-only, redacted summary: its latest messages and every failed tool call.

    With ``query``, every occurrence of that text instead; with ``message_index``,
    that one message in full. Message text is already redacted by get_transcript.
    """
    from services.monitor.chat_audit import get_transcript

    private = _answer_is_private()
    with _audit_cursor(user_id) as (cur, org_id):
        # get_transcript validates the id (constant message on a bad one).
        # tail: the agent reports a chat's latest messages, so load the last ones.
        transcript = _audit_call(lambda c, o, _r: get_transcript(c, o, conversation_id, tail=True),
                                 cur, org_id, None)
    if transcript is None:
        raise IntrospectionError("Conversation not found.")

    chat = transcript["chat"]
    out = {
        "conversation": {
            "id": chat["id"], **({"title": chat["title"]} if private else {}),
            **_who(chat),
            "source": chat["source"], "status": chat["status"],
            "started_at": chat["created_at"], "updated_at": chat["updated_at"],
            "messages": chat["message_count"], "link": chat["link"],
        },
        "issues": [
            {"issue": i["category"], "tool": i["tool_name"], "message_index": i["message_index"],
             **({"reason": truncate(i["summary"], TRANSCRIPT_INPUT_CHARS)} if private else {})}
            for i in transcript["issues"]
        ],
    }
    if not private:
        out["note"] = SHARED_CHANNEL_NOTE
        return out

    if query:
        hits = _query_hits(transcript["messages"], query)
        out["query"] = {"text": query, "found": len(hits), "occurrences": hits}
        return out
    if message_index is not None:
        message = next((m for m in transcript["messages"] if m["id"] == message_index), None)
        if message is None:
            raise IntrospectionError("No message with that index in this conversation.")
        out["message"] = {
            "index": message["id"], "from": "user" if message["sender"] == "user" else "aurora",
            "text": truncate(message["text"], FULL_MESSAGE_CHARS),
            "failed_tool_calls": [
                {"tool": tc["tool_name"], "input": truncate(tc["input"], TRANSCRIPT_INPUT_CHARS),
                 "reason": tc["error"] or ""}
                for tc in message["toolCalls"] if tc["status"] == "error"
            ],
        }
        return out

    shown = transcript["messages"][-TRANSCRIPT_MESSAGES:]
    out["messages_shown"] = (
        f"last {len(shown)} of {chat['message_count']}, each up to {TRANSCRIPT_TEXT_CHARS} characters; "
        "pass query to find exact text anywhere, or message_index to read one message in full"
    )
    out["messages"] = [
        {
            "index": m["id"], "from": "user" if m["sender"] == "user" else "aurora",
            "text": truncate(m["text"], TRANSCRIPT_TEXT_CHARS),
            "failed_tool_calls": [
                {"tool": tc["tool_name"], "input": truncate(tc["input"], TRANSCRIPT_INPUT_CHARS),
                 "reason": tc["error"] or ""}
                for tc in m["toolCalls"] if tc["status"] == "error"
            ],
        }
        for m in shown
    ]
    return out
