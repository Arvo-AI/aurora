"""Railway agent tools: read a project's deployments, logs and metrics.

Available when an admin saved a Railway access token beside the alert webhook.
Each tool sends one of the fixed read queries in
``services/alert_sources/railway_api.py``; the model supplies ids, limits and
times, never a query. Nothing here deploys, restarts or changes anything, and
nothing reads variables.
"""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from services.alert_sources import railway_api
from utils.secrets.secret_ref_utils import get_user_token_data

logger = logging.getLogger(__name__)

_ID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_MAX_LOG_LINES = 500
_MAX_LINE = 2000
# What one answer may add to the agent's context, in characters of log text.
_LOG_BUDGET = 30000
_MAX_FILTER = 500
_MAX_DEPLOYMENTS = 50
_MAX_POINTS = 60
_MAX_HOURS = 24 * 30
# The keys of a deployment's free-form ``meta`` worth showing. Not the start,
# build or pre-deploy commands, which can carry a secret typed inline.
_META_KEYS = ("repo", "branch", "commitHash", "commitMessage", "commitAuthor", "image", "reason", "prNumber")
_MEASUREMENTS = (
    "CPU_USAGE", "CPU_LIMIT", "MEMORY_USAGE_GB", "MEMORY_LIMIT_GB",
    "NETWORK_RX_GB", "NETWORK_TX_GB", "DISK_USAGE_GB", "EPHEMERAL_DISK_USAGE_GB",
)
_DEFAULT_MEASUREMENTS = ["CPU_USAGE", "CPU_LIMIT", "MEMORY_USAGE_GB", "MEMORY_LIMIT_GB"]
_LOG_QUERIES = {"deploy": railway_api.DEPLOYMENT_LOGS, "build": railway_api.BUILD_LOGS}

_STAMP = "%Y-%m-%dT%H:%M:%SZ"
_ID_HELP = "the id from the alert (get_alert_field) or from railway_get_project, not a name"


def _credentials(user_id: Optional[str]) -> Optional[Dict[str, Any]]:
    try:
        creds = get_user_token_data(user_id, "railway") if user_id else None
    except Exception:
        logger.warning("[railway] Could not read the stored connection", exc_info=True)
        return None
    return creds if creds and creds.get("api_token") else None


def is_railway_connected(user_id: str) -> bool:
    """Whether a Railway access token is saved. The alert webhook alone is not enough."""
    return _credentials(user_id) is not None


class _Refused(Exception):
    """The request cannot be made, or Railway refused it. The text is for the agent."""


def _reach(creds: Dict[str, Any]) -> str:
    if creds.get("token_kind") != "project":
        return ""
    project = creds.get("project") or creds.get("project_id") or "one project"
    environment = creds.get("environment") or "one environment"
    return (
        f" The saved token is a project token: it reads only project '{project}', environment"
        f" '{environment}'. If the alert is from another project or environment, say in the report"
        " that Railway could not be read for it, and carry on."
    )


# Railway's errors for the parts of this tool call's answers it left out.
_partial: ContextVar[Optional[List[str]]] = ContextVar("railway_partial", default=None)


def _ask(user_id: Optional[str], query: str, variables: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Railway's data for one fixed query, and the stored connection."""
    creds = _credentials(user_id)
    if creds is None:
        raise _Refused("No Railway access token is saved. Do not retry.")
    try:
        data, refusal = railway_api.ask(query, creds["api_token"], creds.get("token_kind"), variables)
    except railway_api.Unreachable as exc:
        raise _Refused(f"Could not reach Railway ({exc}). Try once more, then carry on without it.") from exc
    if data is None:
        raise _Refused(f"Railway refused the request: {refusal}.{_reach(creds)}")
    notes = _partial.get()
    if refusal and notes is not None:
        notes.append(refusal)
    return data, creds


def _id(value: Optional[str], name: str, required: bool = False) -> Optional[str]:
    value = (value or "").strip()
    if not value:
        if required:
            raise _Refused(f"{name} is required: {_ID_HELP}.")
        return None
    if not _ID.match(value):
        raise _Refused(f"{name} must be a Railway id (a UUID): {_ID_HELP}.")
    return value.lower()


def _time(value: Optional[str], name: str) -> Optional[str]:
    """An ISO 8601 time as Railway takes it, in UTC."""
    if not value or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise _Refused(f"{name} must be an ISO 8601 time, such as 2026-01-31T14:05:00Z.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(_STAMP)


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    return max(low, min(high, value)) if isinstance(value, int) and not isinstance(value, bool) else default


def _nodes(connection: Any) -> List[Dict[str, Any]]:
    edges = connection.get("edges") if isinstance(connection, dict) else None
    nodes = (edge.get("node") for edge in edges or [] if isinstance(edge, dict))
    return [node for node in nodes if isinstance(node, dict)]


def _answer(run) -> str:
    notes: List[str] = []
    started = _partial.set(notes)
    try:
        answer = run()
        if notes:
            answer["partial"] = (
                f"Railway answered only in part ({notes[0]}). What it could not read is missing"
                " from this answer: do not take a missing field as empty or as no error."
            )
        return json.dumps(answer, default=str)
    except _Refused as exc:
        return json.dumps({"error": str(exc)})
    except Exception:
        logger.exception("[railway] A read failed")
        return json.dumps({"error": "The Railway read failed inside Aurora. Carry on without it."})
    finally:
        _partial.reset(started)


# --- project ---------------------------------------------------------------------


class RailwayProjectArgs(BaseModel):
    project_id: Optional[str] = Field(
        default=None,
        description="The project's id (resource.project.id of the alert). Optional when a project token is saved.",
    )


def railway_get_project(project_id: Optional[str] = None, user_id: Optional[str] = None, **kwargs) -> str:
    """A project's services and environments, with their ids."""
    def run() -> Dict[str, Any]:
        creds = _credentials(user_id) or {}
        wanted = _id(project_id, "project_id") or _id(creds.get("project_id"), "project_id", required=True)
        data, _ = _ask(user_id, railway_api.PROJECT, {"id": wanted})
        project = data.get("project") or {}
        return {
            "id": project.get("id"),
            "name": project.get("name"),
            "services": [{"id": n.get("id"), "name": n.get("name")} for n in _nodes(project.get("services"))],
            "environments": [
                {"id": n.get("id"), "name": n.get("name"), "pull_request_environment": bool(n.get("isEphemeral"))}
                for n in _nodes(project.get("environments"))
            ],
        }
    return _answer(run)


# --- deployments -----------------------------------------------------------------


class RailwayDeploymentsArgs(BaseModel):
    service_id: Optional[str] = Field(default=None, description="The service's id (resource.service.id of the alert).")
    environment_id: Optional[str] = Field(
        default=None, description="The environment's id (resource.environment.id of the alert).",
    )
    project_id: Optional[str] = Field(default=None, description="The project's id (resource.project.id of the alert).")
    limit: int = Field(default=10, description=f"How many of the most recent deployments, up to {_MAX_DEPLOYMENTS}.")


def _deployment(node: Dict[str, Any]) -> Dict[str, Any]:
    meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
    shown = {key: str(meta[key])[:300] for key in _META_KEYS if meta.get(key) not in (None, "")}
    return {
        "id": node.get("id"),
        "status": node.get("status"),
        "created_at": node.get("createdAt"),
        "status_updated_at": node.get("statusUpdatedAt"),
        "service_id": node.get("serviceId"),
        "environment_id": node.get("environmentId"),
        "stopped": node.get("deploymentStopped"),
        "url": node.get("staticUrl"),
        **shown,
    }


def railway_list_deployments(
    service_id: Optional[str] = None,
    environment_id: Optional[str] = None,
    project_id: Optional[str] = None,
    limit: int = 10,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """The most recent deployments of a service, newest first."""
    def run() -> Dict[str, Any]:
        scope = {
            "serviceId": _id(service_id, "service_id"),
            "environmentId": _id(environment_id, "environment_id"),
            "projectId": _id(project_id, "project_id"),
        }
        scope = {key: value for key, value in scope.items() if value}
        if not scope:
            raise _Refused("Give service_id (and environment_id), or project_id.")
        first = _clamp(limit, 1, _MAX_DEPLOYMENTS, 10)
        data, _ = _ask(user_id, railway_api.DEPLOYMENTS, {"input": scope, "first": first})
        return {"deployments": [_deployment(node) for node in _nodes(data.get("deployments"))[:first]]}
    return _answer(run)


# --- logs ------------------------------------------------------------------------


class RailwayLogsArgs(BaseModel):
    deployment_id: str = Field(
        description="The deployment's id (resource.deployment.id of the alert, or from railway_list_deployments).",
    )
    kind: Literal["deploy", "build", "http", "events"] = Field(
        default="deploy",
        description=(
            "'deploy': what the service printed while running. 'build': the build log. "
            "'http': one record per request (path, status, duration). "
            "'events': the steps of the deployment and the error of a step that failed."
        ),
    )
    limit: int = Field(default=200, description=f"How many lines, up to {_MAX_LOG_LINES}. The newest are returned.")
    filter: Optional[str] = Field(
        default=None,
        description=(
            "Railway's log filter, for example '@level:error', '\"timeout\"' or, for http logs, "
            "'@httpStatus:500'. Not used for 'events'."
        ),
    )
    start: Optional[str] = Field(
        default=None, description="Only lines at or after this ISO 8601 time. For 'deploy' and 'build' logs.",
    )
    end: Optional[str] = Field(
        default=None, description="Only lines at or before this ISO 8601 time. For 'deploy' and 'build' logs.",
    )


def _within_budget(rows: List[Dict[str, Any]], size) -> Tuple[List[Dict[str, Any]], bool]:
    """The newest of *rows* (given oldest first) that fit the budget, oldest first."""
    kept: List[Dict[str, Any]] = []
    used = 0
    for row in reversed(rows):
        used += size(row)
        if used > _LOG_BUDGET and kept:
            return kept[::-1], True
        kept.append(row)
    return kept[::-1], False


def _cut(text: str) -> str:
    """*text* within the line limit, saying so when the end was dropped."""
    if len(text) <= _MAX_LINE:
        return text
    return f"{text[:_MAX_LINE]} [cut: {len(text) - _MAX_LINE} more characters not shown]"


def _line(row: Dict[str, Any]) -> Dict[str, Any]:
    message = row.get("message") if isinstance(row.get("message"), str) else ""
    return {"time": row.get("timestamp"), "severity": row.get("severity"), "message": _cut(message)}


def _events(user_id: Optional[str], deployment: str, count: int) -> Dict[str, Any]:
    data, _ = _ask(user_id, railway_api.DEPLOYMENT_EVENTS, {"id": deployment, "first": min(count, 100)})
    steps = []
    for node in _nodes(data.get("deploymentEvents")):
        payload = node.get("payload") if isinstance(node.get("payload"), dict) else {}
        step = {"step": node.get("step"), "started": node.get("createdAt"), "completed": node.get("completedAt")}
        step.update({key: _cut(str(value)) for key, value in payload.items() if value not in (None, "", False)})
        steps.append(step)
    return {"deployment_id": deployment, "kind": "events", "events": steps}


def _http_rows(user_id: Optional[str], variables: Dict[str, Any]) -> List[Dict[str, Any]]:
    data, _ = _ask(user_id, railway_api.HTTP_LOGS, variables)
    rows = (row for row in data.get("httpLogs") or [] if isinstance(row, dict))
    return [{key: value for key, value in row.items() if value not in (None, "")} for row in rows]


def _log_rows(user_id: Optional[str], kind: str, variables: Dict[str, Any]) -> List[Dict[str, Any]]:
    data, _ = _ask(user_id, _LOG_QUERIES[kind], variables)
    name = "deploymentLogs" if kind == "deploy" else "buildLogs"
    return [_line(row) for row in data.get(name) or [] if isinstance(row, dict)]


def _log_filter(value: Optional[str]) -> Optional[str]:
    text = (value or "").strip() or None
    if text and len(text) > _MAX_FILTER:
        raise _Refused(f"filter is too long ({_MAX_FILTER} characters at most).")
    return text


def _logs(user_id: Optional[str], deployment: str, kind: str, count: int, text: Optional[str],
          start: Optional[str], end: Optional[str]) -> Dict[str, Any]:
    variables: Dict[str, Any] = {"deploymentId": deployment, "limit": count, "filter": text}
    answer: Dict[str, Any] = {"deployment_id": deployment, "kind": kind}
    notes = []
    if kind == "http":
        if start or end:
            notes.append("start and end do not apply to http logs; the newest records were returned.")
        rows = _http_rows(user_id, variables)
    else:
        variables.update(startDate=_time(start, "start"), endDate=_time(end, "end"))
        rows = _log_rows(user_id, kind, variables)
    # Railway can answer with one line more than was asked for.
    lines, cut = _within_budget(rows[-count:], lambda row: len(json.dumps(row, default=str)))
    answer.update(count=len(lines), lines=lines)
    if cut:
        answer["truncated"] = "Older lines were left out to keep the answer small. Narrow with filter, start or end."
    if not lines:
        notes.append(
            "Railway returned no lines. That is not 'no errors': the deployment may have printed nothing,"
            " the filter may match nothing, or the plan's log retention may have passed."
        )
    if notes:
        answer["note"] = " ".join(notes)
    return answer


def railway_get_logs(
    deployment_id: str,
    kind: str = "deploy",
    limit: int = 200,
    filter: Optional[str] = None,  # noqa: A002 - the name the model sees
    start: Optional[str] = None,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """One deployment's runtime, build or HTTP logs, or the steps it went through."""
    def run() -> Dict[str, Any]:
        deployment = _id(deployment_id, "deployment_id", required=True)
        count = _clamp(limit, 1, _MAX_LOG_LINES, 200)
        if kind == "events":
            return _events(user_id, deployment, count)
        if kind != "http" and kind not in _LOG_QUERIES:
            raise _Refused("kind must be 'deploy', 'build', 'http' or 'events'.")
        return _logs(user_id, deployment, kind, count, _log_filter(filter), start, end)
    return _answer(run)


# --- metrics ---------------------------------------------------------------------


class RailwayMetricsArgs(BaseModel):
    service_id: Optional[str] = Field(default=None, description="The service's id (resource.service.id of the alert).")
    environment_id: Optional[str] = Field(
        default=None, description="The environment's id (resource.environment.id of the alert).",
    )
    project_id: Optional[str] = Field(
        default=None, description="The project's id, for the whole project when no service_id is given.",
    )
    measurements: Optional[List[str]] = Field(
        default=None,
        description=f"Any of {', '.join(_MEASUREMENTS)}. Default: CPU and memory usage with their limits.",
    )
    hours: int = Field(default=3, description="How far back from 'end' to read, in hours (720 at most).")
    end: Optional[str] = Field(default=None, description="The end of the window, as an ISO 8601 time. Default: now.")


def _series(result: Dict[str, Any]) -> Dict[str, Any]:
    points = [
        (p.get("ts"), p.get("value")) for p in result.get("values") or []
        if isinstance(p, dict) and isinstance(p.get("value"), (int, float))
    ]
    series: Dict[str, Any] = {"measurement": result.get("measurement"), "points": len(points)}
    if not points:
        return series
    values = [value for _, value in points]
    peak = max(points, key=lambda point: point[1])
    series.update(
        min=round(min(values), 4), max=round(peak[1], 4), max_at=_when(peak[0]),
        average=round(sum(values) / len(values), 4), latest=round(values[-1], 4),
    )
    # Evenly spaced, and always the last point, so the shape over time is kept.
    step = max(1, -(-len(points) // _MAX_POINTS))
    shown = points[::step]
    if shown[-1] is not points[-1]:
        shown.append(points[-1])
    series["over_time"] = [[_when(ts), round(value, 4)] for ts, value in shown]
    return series


def _when(ts: Any) -> Any:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(_STAMP)
    return ts


def railway_get_metrics(
    service_id: Optional[str] = None,
    environment_id: Optional[str] = None,
    project_id: Optional[str] = None,
    measurements: Optional[List[str]] = None,
    hours: int = 3,
    end: Optional[str] = None,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """CPU, memory, network and disk of a service over a window, summarised."""
    def run() -> Dict[str, Any]:
        wanted = [str(m).strip().upper() for m in measurements or _DEFAULT_MEASUREMENTS]
        unknown = sorted(set(wanted) - set(_MEASUREMENTS))
        if unknown:
            raise _Refused(f"Unknown measurement {', '.join(unknown)}. Use any of {', '.join(_MEASUREMENTS)}.")
        scope = {
            "serviceId": _id(service_id, "service_id"),
            "environmentId": _id(environment_id, "environment_id"),
            "projectId": _id(project_id, "project_id"),
        }
        if not scope["serviceId"] and not scope["projectId"]:
            raise _Refused("Give service_id (and environment_id), or project_id.")
        window = _clamp(hours, 1, _MAX_HOURS, 3)
        until_text = _time(end, "end")
        until = datetime.fromisoformat(until_text.replace("Z", "+00:00")) if until_text else datetime.now(timezone.utc)
        since = until - timedelta(hours=window)
        data, _ = _ask(user_id, railway_api.METRICS, {
            **scope,
            "startDate": since.strftime(_STAMP),
            "endDate": until.strftime(_STAMP),
            "measurements": list(dict.fromkeys(wanted)),
            # About 120 samples over the window, whatever its length.
            "sampleRateSeconds": max(60, window * 3600 // 120),
        })
        results = [r for r in data.get("metrics") or [] if isinstance(r, dict)]
        return {
            "from": since.strftime(_STAMP),
            "to": until.strftime(_STAMP),
            "units": "CPU in vCPU; memory, network and disk in GB",
            "metrics": [_series(result) for result in results],
        }
    return _answer(run)


# (function, name, arguments, description): registered in cloud_tools.py.
RAILWAY_TOOLS = [
    (railway_list_deployments, "railway_list_deployments", RailwayDeploymentsArgs,
     "Railway: the most recent deployments of a service, newest first, each with its id, status, time, "
     "branch and commit. Use it to see what was deployed before an alert and when the service last "
     "deployed successfully. Read-only."),
    (railway_get_logs, "railway_get_logs", RailwayLogsArgs,
     "Railway: one deployment's logs. kind='deploy' for what the service printed while running (the "
     "exception or out-of-memory kill before a crash), 'build' for the build log, 'http' for request "
     "records, 'events' for the steps of the deployment and why one failed. Narrow with filter, start "
     "and end. Read-only."),
    (railway_get_metrics, "railway_get_metrics", RailwayMetricsArgs,
     "Railway: CPU, memory, network and disk of a service over the last hours, with each measurement's "
     "minimum, maximum (and when), average, latest value and points over time. Compare usage with its "
     "limit to see whether a service ran out of memory or CPU. Read-only."),
    (railway_get_project, "railway_get_project", RailwayProjectArgs,
     "Railway: a project's services and environments with their ids. Use it when the alert does not "
     "carry an id you need. Read-only."),
]
