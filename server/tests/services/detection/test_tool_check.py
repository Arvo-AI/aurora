"""A check that calls one of Aurora's read tools.

It runs every 15 minutes with nobody watching, so the cases here are the ones
where it must not call a tool that writes, must not run as someone else, and
must not look healthy when it could not read.
"""
import ast
import json
import pathlib
import time

import pytest

from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from services.detection import execution
from chat.backend.agent.orchestrator.select_skills import _TOOL_METADATA
from services.detection.tool_check import describe, problem, reading

# The tools marked as only ever reading, in the agent's one tool table.
READ_TOOLS = {name for name, meta in _TOOL_METADATA.items() if meta.get("read_only")}

_TOOLS_DIR = pathlib.Path(__file__).resolve().parents[3] / "chat" / "backend" / "agent" / "tools"

_CHECK = {
    "name": "active-incidents", "tool": "list_incidentio_incidents", "args": {"status": "live"},
    "path": "length(incidents)", "assertion": {"expect": "number", "op": "eq", "value": 0},
}


def _registered_tool_names():
    """Every tool name given to a StructuredTool in the agent's tools package."""
    names = set()
    for source in _TOOLS_DIR.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Tuple) and len(node.elts) >= 2:
                value = node.elts[1]
            elif isinstance(node, ast.Call) and len(node.args) >= 2:
                value = node.args[1]  # the Notion tools: _spec(func, name, schema, description)
            elif isinstance(node, ast.keyword) and node.arg == "name":
                value = node.value
            else:
                continue
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                names.add(value.value)
    return names


def test_every_read_tool_is_a_tool_the_agent_has():
    # A renamed tool would leave a name here that no check could ever call.
    assert READ_TOOLS - _registered_tool_names() == set()
    # Stored webhook events, not the alerts' state now: after a resolve the old row still reads alerting.
    assert "grafana_list_alerts" not in READ_TOOLS
    assert len(READ_TOOLS) > 70


def test_a_tool_marked_read_only_is_never_one_marked_as_mutating():
    assert [name for name in READ_TOOLS if _TOOL_METADATA[name].get("mutates")] == []


@pytest.mark.parametrize("tool", [
    "cloudflare_action", "jira_add_comment", "jira_create_issue", "post_slack_message",
    "search_splunk",  # SPL can write: `| outputlookup`, `| delete`
    "spinnaker_rca", "bitbucket_pipelines",  # one of their actions starts a pipeline
    "mcp_list_tools",  # it reads no platform
    # A command is a check through the command guard, never through its runner.
    "cloud_exec", "terminal_exec", "on_prem_kubectl", "laptop_exec", "tailscale_ssh",
    "write_memory", "list_memories", "web_search", "trigger_rca", "save_monitor_checks",
    "a_tool_added_next_year",
])
def test_a_tool_that_can_write_or_that_nobody_has_marked_is_not_a_check(tool):
    assert problem(tool, {}, "").startswith("%s cannot be a check" % tool)


@pytest.mark.parametrize("tool", ["query_datadog", "github_rca", "sqlserver_run_query", "notion_search",
                                  "query_sentry", "mcp_call_tool"])
def test_a_tool_marked_read_only_can_be_a_check(tool):
    assert problem(tool, {}, "") == ""


@pytest.mark.parametrize("args, said", [
    ({"user_id": "someone-else"}, "args must not set user_id"),
    ({"session_id": "s", "user_id": "u2"}, "args must not set session_id, user_id"),
    ({"state": "alerting"}, ""),  # a tool's own filter, not Aurora's
    (["live"], "args must be an object"),
    ({"q": "x" * 4001}, "args must be at most 4000 characters as JSON"),
    ({"q": float("nan")}, ""),  # json.dumps writes NaN; the tool's schema decides
])
def test_args_that_could_run_the_tool_as_someone_else_or_are_not_an_object_are_refused(args, said):
    assert problem("query_datadog", args, "") == said


@pytest.mark.parametrize("path, said", [
    ("incidents[", "path is not a JMESPath expression"),
    ("a" * 301, "path must be at most 300 characters"),
    ("length(incidents[?status=='live'])", ""),
])
def test_a_path_must_be_a_short_jmespath(path, said):
    assert problem("list_incidentio_incidents", {}, path) == said


@pytest.mark.parametrize("raw, path, read", [
    ('{"incidents": [{"id": 1}, {"id": 2}]}', "length(incidents)", "2"),
    ('{"incidents": [{"name": "db"}, {"name": "api"}]}', "incidents[].name", "db\napi"),
    ('{"incidents": [{"id": 1}]}', "incidents", '{"id": 1}'),
    ('{"status": "ok"}', "status", "ok"),
    ('{"status": "ok"}', "missing", ""),
    ("plain text answer", "", "plain text answer"),
])
def test_the_path_picks_the_value_and_a_list_is_one_line_per_item(raw, path, read):
    assert reading(raw, path) == (read, "")


@pytest.mark.parametrize("raw, said", [
    ('{"error": "Datadog is not connected"}', "Datadog is not connected"),
    ('{"error": true, "message": "rate limited"}', "rate limited"),
    # An MCP call that was refused says which rule refused it.
    ('{"error": "read_only_mode", "detail": "\'drop\' writes, and Ask mode is read-only."}',
     "read_only_mode: 'drop' writes, and Ask mode is read-only."),
    ("not json", "the tool's answer is not JSON, so path cannot be applied"),
    # Named: pytest prints a case's values as its name, and CI spent 30 minutes on each 2 MB line.
    pytest.param('{"x": "%s"}' % ("a" * 2_000_000), "the tool's answer is over 2000000 characters: narrow its args",
                 id="an answer over the limit"),
])
def test_an_answer_that_is_an_error_or_cannot_be_searched_is_never_read_as_healthy(raw, said):
    assert reading(raw, "length(x)") == ("", said)


@pytest.mark.parametrize("answer, said", [
    # One broker of several is down: the path would count only the ones that answered.
    ({"results_by_account": {"b1": {"nodes": []}, "b2": {"error": "connection refused"}}}, "b2: connection refused"),
    # Every result was dropped for its size, so count reads 0.
    ({"success": True, "results": [], "count": 0, "truncated_all": True}, "the tool's results were too large"),
    # Railway answered some fields and gave an error for the others.
    ({"metrics": [], "partial": "Railway answered only in part (timeout)."}, "Railway answered only in part"),
])
def test_an_answer_with_part_of_it_missing_is_never_read_as_healthy(answer, said):
    output, error = reading(json.dumps(answer), "length(@)")
    assert output == ""
    assert error.startswith(said)


def test_a_selected_string_is_read_as_the_string_it_is():
    # Not as the list it spells.
    assert reading(json.dumps({"message": "[1,2]"}), "message") == ("[1,2]", "")


def test_each_item_of_a_selected_list_is_one_line_that_counts():
    from services.detection.assertion import evaluate

    output, error = reading(json.dumps({"entries": ["db", "first\nsecond", "", {"a": 1}]}), "entries")
    assert error == ""
    assert output.split("\n") == ["db", '"first\\nsecond"', '""', '{"a": 1}']
    assert evaluate({"expect": "lines", "op": "eq", "value": 4}, output).status == STATUS_PASS


def test_a_path_that_would_fill_the_servers_memory_runs_apart_and_fails(monkeypatch):
    from utils import jmespath_query
    monkeypatch.setattr(jmespath_query, "QUERY_MEMORY_BYTES", 256 * 1024 * 1024)
    monkeypatch.setattr(jmespath_query, "QUERY_CPU_SECONDS", 2)
    read, said = reading('{"data": [1, 2]}', "data" + "|[@,@]" * 40)
    assert read == ""
    assert said.startswith("path could not be applied: it failed.")


def test_a_check_is_described_by_what_it_calls():
    assert describe(_CHECK) == 'list_incidentio_incidents {"status": "live"} | path length(incidents)'


# --- running one ---------------------------------------------------------------------------------

class _Tool:
    def __init__(self, answer=None, slow=0.0, raises=None):
        self.answer, self.slow, self.raises, self.calls = answer, slow, raises, []

    def invoke(self, args):
        self.calls.append(args)
        if self.slow:
            time.sleep(self.slow)
        if self.raises:
            raise self.raises
        return self.answer


@pytest.fixture
def offered(monkeypatch):
    """The tool the user's read-only tool set offers, by name: set .tool, see .asked."""
    state = type("Offered", (), {"tool": None, "asked": []})()

    def read_tool(name, user_id, session_id):
        state.asked.append((name, user_id, session_id))
        return state.tool

    monkeypatch.setattr(execution, "_read_tool", read_tool)
    return state


def test_a_tool_check_passes_and_fails_on_the_value_at_its_path(offered):
    offered.tool = _Tool(json.dumps({"incidents": []}))
    assert execution.judge(_CHECK, "u1", "monitor-beat-a1").status == STATUS_PASS
    offered.tool = _Tool(json.dumps({"incidents": [{"id": 7}]}))
    verdict = execution.judge(_CHECK, "u1", "monitor-beat-a1")
    assert (verdict.status, verdict.observed) == (STATUS_FAIL, "1")
    assert offered.asked[0] == ("list_incidentio_incidents", "u1", "detection-check-monitor-beat-a1")
    assert offered.tool.calls == [{"status": "live"}]


def test_a_stored_check_naming_a_tool_that_writes_is_never_called(offered):
    # The row was changed after it was validated.
    offered.tool = _Tool("{}")
    verdict = execution.judge(dict(_CHECK, tool="cloudflare_action"), "u1", "c1")
    assert verdict.status == STATUS_ERROR
    assert offered.asked == []
    assert offered.tool.calls == []


def test_a_tool_the_owner_does_not_have_could_not_run(offered):
    verdict = execution.judge(_CHECK, "u1", "c1")
    assert (verdict.status, verdict.ran) == (STATUS_ERROR, False)
    assert "not connected, or not open to this monitor's owner" in verdict.detail


def test_a_tool_that_does_not_answer_in_time_could_not_run(offered):
    offered.tool = _Tool("{}", slow=2)
    started = time.monotonic()
    verdict = execution.judge(_CHECK, "u1", "c1", timeout=1)
    assert time.monotonic() - started < 1.9
    assert (verdict.status, verdict.ran) == (STATUS_ERROR, False)
    assert verdict.detail == "list_incidentio_incidents did not answer within 1s"


def test_calls_past_their_limit_hold_their_place_until_they_end(offered, monkeypatch):
    # A source that never answers must not pile up threads, one more every heartbeat.
    import threading
    monkeypatch.setattr(execution, "_MAX_TOOL_CALLS", 1)
    monkeypatch.setattr(execution, "_tool_calls", threading.BoundedSemaphore(1))
    answered = threading.Event()

    class Hung(_Tool):
        def invoke(self, args):
            self.calls.append(args)
            answered.wait(5)
            return "{}"

    offered.tool = Hung()
    assert execution.judge(_CHECK, "u1", "c1", timeout=1).detail.endswith("did not answer within 1s")
    verdict = execution.judge(_CHECK, "u1", "c1", timeout=1)
    assert (verdict.status, verdict.ran) == (STATUS_ERROR, False)
    assert verdict.detail == "1 earlier tool calls have not finished; list_incidentio_incidents was not called"
    assert len(offered.tool.calls) == 1
    answered.set()
    deadline = time.monotonic() + 5
    while not execution._tool_calls.acquire(blocking=False):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    execution._tool_calls.release()
    offered.tool = _Tool(json.dumps({"incidents": []}))
    assert execution.judge(_CHECK, "u1", "c1").status == STATUS_PASS


def test_a_tool_set_that_does_not_load_in_time_could_not_run(offered, monkeypatch):
    # The first build loads the user's MCP servers, and one of those can hang.
    monkeypatch.setattr(execution, "_TOOLS_SECONDS", 1)
    offered.tool = _Tool("{}")
    monkeypatch.setattr(execution, "_read_tool", lambda *args: time.sleep(2) or offered.tool)
    verdict = execution.judge(_CHECK, "u1", "c1", timeout=1)
    assert (verdict.status, verdict.ran) == (STATUS_ERROR, False)
    assert verdict.detail == "the tools did not load within 1s"
    # Once loaded, the tool is not called for an answer nobody waits for, and its place is given back.
    deadline = time.monotonic() + 5
    while not execution._tool_calls.acquire(blocking=False):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    execution._tool_calls.release()
    assert offered.tool.calls == []


def test_args_the_tool_refuses_are_named_without_their_value(offered):
    from pydantic import BaseModel, ValidationError

    class Args(BaseModel):
        limit: int

    try:
        Args(limit="secret-looking-value")
    except ValidationError as exc:
        offered.tool = _Tool(raises=exc)
    verdict = execution.judge(_CHECK, "u1", "c1")
    assert verdict.status == STATUS_ERROR
    assert verdict.detail.startswith("args do not fit list_incidentio_incidents: limit:")
    assert "secret-looking-value" not in verdict.detail


def test_any_other_failure_of_the_tool_is_named_by_its_kind_only(offered):
    offered.tool = _Tool(raises=RuntimeError("GET https://x/?token=abc failed"))
    verdict = execution.judge(_CHECK, "u1", "c1")
    assert verdict.detail == "list_incidentio_incidents failed (RuntimeError)"


def test_the_tool_set_is_the_users_read_only_one_and_the_callers_context_comes_back(monkeypatch):
    import sys
    from types import ModuleType
    from utils.cloud import cloud_utils

    cloud_tools = ModuleType("chat.backend.agent.tools.cloud_tools")
    monkeypatch.setitem(sys.modules, cloud_tools.__name__, cloud_tools)

    seen = {}

    class Named:
        def __init__(self, name):
            self.name = name

    def get_cloud_tools():
        seen.update(cloud_utils.get_user_context(), mode=cloud_utils.get_mode_from_context(),
                    state=cloud_utils.get_state_context())
        return [Named("query_datadog"), Named("list_incidentio_incidents")]

    cloud_tools.get_cloud_tools = get_cloud_tools
    class AgentTurn:
        mode = "agent"  # outranks the context's mode when tools are built

    turn = AgentTurn()
    cloud_utils.set_user_context(user_id="agent-user", session_id="agent-session", mode="agent", state=turn)
    try:
        tool = execution._read_tool("list_incidentio_incidents", "u1", "detection-check-c1")
        assert tool.name == "list_incidentio_incidents"
        assert (seen["user_id"], seen["session_id"], seen["mode"]) == ("u1", "detection-check-c1", "ask")
        assert seen["state"] is None
        assert cloud_utils.get_mode_from_context() == "agent"
        assert cloud_utils.get_state_context() is turn
        assert cloud_utils.get_user_context()["session_id"] == "agent-session"
        # Only the read tools are ever looked up.
        seen.clear()
        assert execution._read_tool("cloud_exec", "u1", "s") is None
        assert seen == {}
    finally:
        for field in ("user_id", "session_id", "mode", "state"):
            cloud_utils._set_ctx(field, None)


def test_an_mcp_check_is_called_under_the_rules_of_a_monitors_run(monkeypatch):
    import sys
    from types import ModuleType

    asked = {}

    class Named:
        def __init__(self, name):
            self.name = name

    def get_custom_mcp_tools(user_id, **rules):
        asked.update(rules, user_id=user_id)
        return [Named("mcp_list_tools"), Named("mcp_call_tool")]

    cloud_tools = ModuleType("chat.backend.agent.tools.cloud_tools")
    cloud_tools.run_async_in_thread = object()
    mcp_tools = ModuleType("chat.backend.agent.tools.custom_mcp_tools")
    mcp_tools.get_custom_mcp_tools = get_custom_mcp_tools
    for module in (cloud_tools, mcp_tools):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    assert execution._read_tool("mcp_call_tool", "u1", "detection-check-c1").name == "mcp_call_tool"
    # In the background a tool that needs a person's yes is refused, and in Ask mode one that is not a read.
    assert asked == {"user_id": "u1", "is_background": True, "mode": "ask",
                     "run_async_in_thread": cloud_tools.run_async_in_thread}


def test_a_tools_error_that_reads_like_lost_access_did_not_reach_what_it_reads(offered):
    offered.tool = _Tool(json.dumps({"error": "401 Unauthorized"}))
    assert execution.judge(_CHECK, "u1", "c1").ran is False
    offered.tool = _Tool(json.dumps({"error": "no incident with that id"}))
    assert execution.judge(_CHECK, "u1", "c1").ran is True


def test_a_tool_is_built_and_called_with_the_access_the_check_runs_with(offered, monkeypatch):
    # It runs in a thread of its own, where nothing is pinned unless it is carried over.
    from utils.auth import connector_access as ca

    seen = []
    monkeypatch.setattr(execution, "_read_tool", lambda *_a: seen.append(ca.pinned_access()) or offered.tool)
    offered.tool = _Tool("{}")
    pinned = ca.Access([], [], [], ["aurora"])
    token = ca.push_connector_access(pinned)
    try:
        execution.judge(_CHECK, "u1", "c1")
    finally:
        ca.pop_connector_access(token)
    execution.judge(_CHECK, "u1", "c1")
    assert seen == [pinned, None]
