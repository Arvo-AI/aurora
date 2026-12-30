"""Railway's GraphQL API, as Aurora uses it: a fixed set of read queries.

Railway has no read-only token, and the same endpoint that reads logs also
deploys, deletes and returns variables. So nothing here takes a query from a
caller's text: every document sent is one of the constants below, each a
``query`` that selects no variable, secret or token, and only the variables
are filled in. A test holds the constants to that.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import requests

GRAPHQL_URL = "https://backboard.railway.com/graphql/v2"

# What a token is, asked when it is saved. The second is answered for an
# account token and for a workspace token alike.
PROJECT_TOKEN = "query { projectToken { projectId project { name } environment { name } } }"
API_TOKEN = "query { apiToken { workspaces { name } } }"

PROJECT = (
    "query($id: String!) { project(id: $id) { id name"
    " services { edges { node { id name } } }"
    " environments { edges { node { id name isEphemeral } } } } }"
)
DEPLOYMENTS = (
    "query($input: DeploymentListInput!, $first: Int) { deployments(input: $input, first: $first) {"
    " edges { node { id status createdAt statusUpdatedAt serviceId environmentId"
    " deploymentStopped staticUrl meta } } } }"
)
_LOG_ARGS = "$deploymentId: String!, $limit: Int, $filter: String, $startDate: DateTime, $endDate: DateTime"
_LOG_PASS = "deploymentId: $deploymentId, limit: $limit, filter: $filter, startDate: $startDate, endDate: $endDate"
DEPLOYMENT_LOGS = f"query({_LOG_ARGS}) {{ deploymentLogs({_LOG_PASS}) {{ timestamp severity message }} }}"
BUILD_LOGS = f"query({_LOG_ARGS}) {{ buildLogs({_LOG_PASS}) {{ timestamp severity message }} }}"
HTTP_LOGS = (
    "query($deploymentId: String!, $limit: Int, $filter: String) {"
    " httpLogs(deploymentId: $deploymentId, limit: $limit, filter: $filter) {"
    " timestamp method path httpStatus totalDuration upstreamRqDuration"
    " responseDetails upstreamErrors edgeRegion requestId } }"
)
DEPLOYMENT_EVENTS = (
    "query($id: String!, $first: Int) { deploymentEvents(id: $id, first: $first) { edges { node {"
    " step createdAt completedAt"
    " payload { error reason detail attempt maxAttempts durationMs skipped } } } } }"
)
METRICS = (
    "query($startDate: DateTime!, $endDate: DateTime, $measurements: [MetricMeasurement!]!,"
    " $projectId: String, $environmentId: String, $serviceId: String, $sampleRateSeconds: Int) {"
    " metrics(startDate: $startDate, endDate: $endDate, measurements: $measurements,"
    " projectId: $projectId, environmentId: $environmentId, serviceId: $serviceId,"
    " sampleRateSeconds: $sampleRateSeconds) { measurement values { ts value } } }"
)

_MAX_REASON = 300


class Unreachable(Exception):
    """Railway gave no answer to the query either way."""


def auth_header(token: str, kind: Optional[str]) -> Dict[str, str]:
    """Railway takes a project token in a header of its own."""
    if kind == "project":
        return {"Project-Access-Token": token}
    return {"Authorization": f"Bearer {token}"}


def ask(
    query: str, token: str, kind: Optional[str], variables: Optional[Dict[str, Any]] = None, timeout: int = 20,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Railway's answer to one of the queries above: ``(data, error)``.

    Railway answers a token it does not accept, or an id the token cannot
    reach, with HTTP 200 and an error in the body: with no data, the error is
    that refusal, in Railway's words. With data, it is Railway's error for a
    part it could not answer (a field left null), or None when it answered
    whole. Anything else raises Unreachable.
    """
    payload: Dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = {k: v for k, v in variables.items() if v is not None}
    try:
        # No redirects: the token is in a header, and goes to this host only.
        reply = requests.post(
            GRAPHQL_URL, json=payload, headers=auth_header(token, kind), timeout=timeout, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise Unreachable("the request failed") from exc
    if reply.status_code != 200:
        raise Unreachable(f"HTTP {reply.status_code}")
    try:
        body = reply.json()
    except ValueError as exc:
        raise Unreachable("the answer was not JSON") from exc
    if not isinstance(body, dict):
        raise Unreachable("the answer was not JSON")
    errors = body.get("errors")
    error = _first_error(errors)
    data = body.get("data")
    if isinstance(data, dict) and any(value is not None for value in data.values()):
        return data, (error or "an unnamed error") if errors else None
    return None, error or "no data"


def _first_error(errors: Any) -> Optional[str]:
    """The message of the first GraphQL error, cut to a length the agent can read."""
    first = errors[0] if isinstance(errors, list) and errors else None
    message = first.get("message") if isinstance(first, dict) else None
    return message[:_MAX_REASON] if isinstance(message, str) and message else None
