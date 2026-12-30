"""The Railway agent tools: fixed read queries, checked inputs, small answers."""

import json
import re
from unittest.mock import MagicMock

import pytest

from chat.backend.agent.tools import railway_tool
from services.alert_sources import railway_api

USER = "user-1"
SERVICE = "11111111-1111-4111-8111-111111111111"
ENVIRONMENT = "22222222-2222-4222-8222-222222222222"
PROJECT = "33333333-3333-4333-8333-333333333333"
DEPLOYMENT = "44444444-4444-4444-8444-444444444444"

QUERIES = {name: value for name, value in vars(railway_api).items() if name.isupper() and not name.startswith("_") and name != "GRAPHQL_URL"}


@pytest.fixture
def railway(monkeypatch):
    """A saved token, and Railway's answer to each request."""
    asked = {
        "creds": {"webhook_secret": "s", "api_token": "tok-1", "token_kind": "account"},
        "answer": {"data": {}},
        "requests": [],
    }

    def post(url, json, headers, timeout, allow_redirects):
        assert url == railway_api.GRAPHQL_URL
        assert allow_redirects is False
        asked["requests"].append((json, headers))
        answer = asked["answer"]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return MagicMock(status_code=answer)
        reply = MagicMock(status_code=200)
        reply.json.return_value = answer
        return reply

    monkeypatch.setattr(railway_api.requests, "post", post)
    monkeypatch.setattr(railway_tool, "get_user_token_data", lambda user_id, provider: asked["creds"])
    return asked


def _call(tool, **arguments):
    return json.loads(tool(user_id=USER, **arguments))


# --- what can be sent --------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_every_document_is_a_read_that_selects_no_secret(name):
    document = QUERIES[name]
    assert document.startswith("query")
    assert "mutation" not in document
    assert "subscription" not in document
    assert not re.search(r"variable|secret|password|credential|\btoken\b|\bkey\b", document, re.IGNORECASE)


def test_a_tool_sends_a_fixed_document_and_puts_model_text_in_variables_only(railway):
    railway["answer"] = {"data": {"deploymentLogs": []}}
    injected = '") { x } } mutation { deploymentRestart(id: "a") } #'

    _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, filter=injected)

    (payload, _), = railway["requests"]
    assert payload["query"] == railway_api.DEPLOYMENT_LOGS
    assert payload["variables"] == {"deploymentId": DEPLOYMENT, "limit": 200, "filter": injected}


@pytest.mark.parametrize("kind,header", [
    ("project", {"Project-Access-Token": "tok-1"}),
    ("account", {"Authorization": "Bearer tok-1"}),
    (None, {"Authorization": "Bearer tok-1"}),
])
def test_the_token_goes_in_the_header_of_its_kind(railway, kind, header):
    railway["creds"]["token_kind"] = kind
    railway["answer"] = {"data": {"deployments": {"edges": []}}}

    _call(railway_tool.railway_list_deployments, service_id=SERVICE)

    assert railway["requests"][0][1] == header


@pytest.mark.parametrize("tool,arguments", [
    (railway_tool.railway_get_logs, {"deployment_id": "api"}),
    (railway_tool.railway_get_logs, {"deployment_id": ""}),
    (railway_tool.railway_get_logs, {"deployment_id": DEPLOYMENT, "kind": "variables"}),
    (railway_tool.railway_get_logs, {"deployment_id": DEPLOYMENT, "filter": "x" * 501}),
    (railway_tool.railway_get_logs, {"deployment_id": DEPLOYMENT, "start": "yesterday"}),
    (railway_tool.railway_list_deployments, {}),
    (railway_tool.railway_list_deployments, {"service_id": f"{SERVICE}' OR 1=1"}),
    (railway_tool.railway_get_metrics, {"environment_id": ENVIRONMENT}),
    (railway_tool.railway_get_metrics, {"service_id": SERVICE, "measurements": ["CPU_USAGE", "VARIABLES"]}),
    (railway_tool.railway_get_metrics, {"service_id": SERVICE, "end": "soon"}),
    (railway_tool.railway_get_project, {}),
])
def test_an_input_that_cannot_be_right_is_refused_before_railway_is_asked(railway, tool, arguments):
    assert "error" in _call(tool, **arguments)
    assert railway["requests"] == []


def test_without_a_saved_token_nothing_is_asked_and_the_tools_are_not_offered(railway):
    railway["creds"] = {"webhook_secret": "s"}

    assert railway_tool.is_railway_connected(USER) is False
    assert "No Railway access token" in _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT)["error"]
    assert railway["requests"] == []


# --- what comes back ---------------------------------------------------------------


def test_a_refusal_is_passed_on_with_what_a_project_token_reaches(railway):
    railway["creds"].update(token_kind="project", project="web", environment="production")
    railway["answer"] = {"data": None, "errors": [{"message": "Deployment not found"}]}

    error = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT)["error"]

    assert "Deployment not found" in error
    assert "'web'" in error
    assert "'production'" in error
    assert "tok-1" not in error


@pytest.mark.parametrize("answer", [429, 502, __import__("requests").ConnectionError("tok-1 down")])
def test_no_answer_from_railway_is_reported_without_the_token(railway, answer):
    railway["answer"] = answer

    error = _call(railway_tool.railway_list_deployments, service_id=SERVICE)["error"]

    assert error.startswith("Could not reach Railway")
    assert "tok-1" not in error


def test_deployments_show_the_commit_and_not_the_commands(railway):
    railway["answer"] = {"data": {"deployments": {"edges": [{"node": {
        "id": DEPLOYMENT, "status": "CRASHED", "createdAt": "2026-01-31T14:00:00Z", "serviceId": SERVICE,
        "meta": {"branch": "main", "commitHash": "abc123", "commitMessage": "m" * 900,
                 "startCommand": "API_KEY=hunter2 node server.js", "serviceManifest": {"deploy": {}}},
    }}]}}}

    deployment, = _call(
        railway_tool.railway_list_deployments, service_id=SERVICE, environment_id=ENVIRONMENT, limit=500,
    )["deployments"]

    assert deployment["status"] == "CRASHED"
    assert deployment["commitHash"] == "abc123"
    assert len(deployment["commitMessage"]) == 300
    assert "startCommand" not in deployment
    assert "serviceManifest" not in deployment
    payload = railway["requests"][0][0]
    assert payload["variables"] == {"input": {"serviceId": SERVICE, "environmentId": ENVIRONMENT}, "first": 50}


def test_logs_keep_the_newest_lines_within_the_budget(railway):
    rows = [{"timestamp": f"t{i}", "severity": "error", "message": f"{i}:" + "x" * 5000} for i in range(41)]
    railway["answer"] = {"data": {"deploymentLogs": rows}}

    answer = _call(
        railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, limit=40,
        start="2026-01-31T14:00:00+02:00", end="2026-01-31T13:00:00Z",
    )

    assert answer["lines"][-1]["time"] == "t40"
    assert answer["lines"][-1]["message"].startswith("40:" + "x" * 1997 + " [cut: ")
    assert answer["count"] == len(answer["lines"]) < 40
    assert "truncated" in answer
    variables = railway["requests"][0][0]["variables"]
    assert variables["startDate"] == "2026-01-31T12:00:00Z"
    assert variables["endDate"] == "2026-01-31T13:00:00Z"


def test_empty_logs_are_not_reported_as_no_errors(railway):
    railway["answer"] = {"data": {"buildLogs": []}}

    answer = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="build")

    assert railway["requests"][0][0]["query"] == railway_api.BUILD_LOGS
    assert answer["count"] == 0
    assert "not 'no errors'" in answer["note"]


def test_empty_http_logs_still_say_the_times_were_not_used(railway):
    railway["answer"] = {"data": {"httpLogs": []}}

    note = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="http", start="2026-01-31T14:00:00Z")["note"]

    assert "do not apply" in note
    assert "not 'no errors'" in note


def test_a_monitors_checks_may_call_every_railway_tool_but_logs():
    """Logs are read for one deployment, so a check on them would go on reading an old one."""
    from chat.backend.agent.orchestrator.select_skills import _TOOL_METADATA

    readable = {name for name, about in _TOOL_METADATA.items() if name.startswith("railway_") and about.get("read_only")}
    assert readable == {"railway_list_deployments", "railway_get_metrics", "railway_get_project"}


def test_http_logs_and_events_use_their_own_documents(railway):
    railway["answer"] = {"data": {"httpLogs": [{"path": "/pay", "httpStatus": 502, "upstreamErrors": ""}]}}
    http = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="http", start="2026-01-31T14:00:00Z")
    railway["answer"] = {"data": {"deploymentEvents": {"edges": [{"node": {
        "step": "HEALTHCHECK", "createdAt": "t1", "completedAt": None,
        "payload": {"error": "service unavailable", "attempt": 3, "skipped": False, "reason": None},
    }}]}}}
    events = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="events")

    assert http["lines"] == [{"path": "/pay", "httpStatus": 502}]
    assert "note" in http
    assert events["events"] == [
        {"step": "HEALTHCHECK", "started": "t1", "completed": None, "error": "service unavailable", "attempt": "3"},
    ]
    assert [payload["query"] for payload, _ in railway["requests"]] == [
        railway_api.HTTP_LOGS, railway_api.DEPLOYMENT_EVENTS,
    ]
    assert "startDate" not in railway["requests"][0][0]["variables"]


def test_a_field_railway_could_not_read_is_reported_as_missing(railway):
    railway["answer"] = {
        "data": {"deploymentEvents": {"edges": [{"node": {"step": "DEPLOY", "createdAt": "t1", "payload": None}}]}},
        "errors": [{"message": "Problem processing request", "path": ["deploymentEvents", "edges", 0, "node", "payload"]}],
    }
    events = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="events")

    assert events["events"] == [{"step": "DEPLOY", "started": "t1", "completed": None}]
    assert "Problem processing request" in events["partial"]
    # A whole answer carries no such note.
    railway["answer"] = {"data": {"deploymentEvents": {"edges": []}}}
    assert "partial" not in _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT, kind="events")


def test_metrics_are_summarised_with_a_bounded_series(railway):
    values = [{"ts": 1769868000 + 60 * i, "value": 0.1 * (i % 7)} for i in range(500)]
    values[123]["value"] = 3.5
    railway["answer"] = {"data": {"metrics": [{"measurement": "MEMORY_USAGE_GB", "values": values}]}}

    answer = _call(
        railway_tool.railway_get_metrics, service_id=SERVICE, environment_id=ENVIRONMENT,
        measurements=["memory_usage_gb"], hours=100000, end="2026-01-31T15:00:00Z",
    )

    series, = answer["metrics"]
    assert series["max"] == 3.5
    assert series["max_at"] == "2026-01-31T16:03:00Z"
    assert series["points"] == 500
    assert len(series["over_time"]) <= 61
    assert series["over_time"][-1][1] == series["latest"]
    variables = railway["requests"][0][0]["variables"]
    assert variables["measurements"] == ["MEMORY_USAGE_GB"]
    assert variables["endDate"] == "2026-01-31T15:00:00Z"
    assert variables["startDate"] == "2026-01-01T15:00:00Z"
    assert "projectId" not in variables


@pytest.mark.parametrize("end", [None, "", "   "])
def test_metrics_with_no_end_read_up_to_now(railway, end):
    railway["answer"] = {"data": {"metrics": []}}

    answer = _call(railway_tool.railway_get_metrics, service_id=SERVICE, hours=2, end=end)

    assert "error" not in answer
    variables = railway["requests"][0][0]["variables"]
    assert answer["to"] == variables["endDate"]
    assert railway_tool.datetime.fromisoformat(variables["endDate"].replace("Z", "+00:00")) > (
        railway_tool.datetime.now(railway_tool.timezone.utc) - railway_tool.timedelta(minutes=5)
    )


def test_a_project_token_names_the_project_when_none_is_given(railway):
    railway["creds"].update(token_kind="project", project_id=PROJECT)
    railway["answer"] = {"data": {"project": {
        "id": PROJECT, "name": "web",
        "services": {"edges": [{"node": {"id": SERVICE, "name": "api"}}]},
        "environments": {"edges": [{"node": {"id": ENVIRONMENT, "name": "production", "isEphemeral": False}}]},
    }}}

    answer = _call(railway_tool.railway_get_project)

    assert railway["requests"][0][0]["variables"] == {"id": PROJECT}
    assert answer["services"] == [{"id": SERVICE, "name": "api"}]
    assert answer["environments"] == [{"id": ENVIRONMENT, "name": "production", "pull_request_environment": False}]


# --- registration ------------------------------------------------------------------


def test_every_tool_is_known_to_the_selector_the_citations_and_the_skill():
    from pathlib import Path

    from chat.background.citation_extractor import _TOOL_NAME_MAPPING
    from chat.backend.agent.orchestrator.select_skills import _TOOL_METADATA

    names = [name for _, name, _, _ in railway_tool.RAILWAY_TOOLS]
    skill = (Path(railway_tool.__file__).parents[1] / "skills/integrations/railway/SKILL.md").read_text()
    front = skill.split("---")[1]
    for name in names:
        assert _TOOL_METADATA[name]["mutates"] is False
        assert name in _TOOL_NAME_MAPPING
        assert f"  - {name}\n" in front


def test_cloud_exec_says_railway_has_no_cli_before_any_policy_or_credential(monkeypatch):
    # Without a token the tools are not offered, and the agent tried them
    # through cloud_exec, where the policy's refusal asked for an allow rule.
    import sys
    import types

    from chat.backend.agent.tools import cloud_exec_tool
    from utils.auth import command_gate

    registry = types.ModuleType("chat.backend.agent.tools.cloud_tools")
    registry.get_tool_capture = lambda: None
    registry.get_current_tool_call_id = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    monkeypatch.setattr(command_gate, "gate_command", lambda **kwargs: pytest.fail("the policy was asked"))
    monkeypatch.setattr(cloud_exec_tool, "get_user_token_data", lambda *a: pytest.fail("a credential was read"))

    answer = json.loads(cloud_exec_tool.cloud_exec(
        "railway", "railway_get_logs", user_id=USER, session_id="s-1", provider_preference="railway",
    ))

    assert answer["success"] is False
    assert answer["code"] == "NO_CLI"
    assert "Railway itself was not checked" in answer["error"]
    assert "Railway connector page" in answer["error"]


def test_a_line_cut_to_the_limit_says_so(railway):
    long = "x" * (railway_tool._MAX_LINE + 50)
    railway["answer"] = {"data": {"deploymentLogs": [
        {"timestamp": "t1", "severity": "error", "message": long},
        {"timestamp": "t2", "severity": "info", "message": "short"},
    ]}}
    lines = _call(railway_tool.railway_get_logs, deployment_id=DEPLOYMENT)["lines"]

    assert lines[0]["message"].endswith("[cut: 50 more characters not shown]")
    assert lines[1]["message"] == "short"
