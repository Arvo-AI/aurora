"""What one run of a check may do and how it is judged.

The runner executes saved commands with the org's cloud access and nobody
watching, so the cases here are the ones where it must refuse or must not
report health it did not see.
"""

import json

import pytest

from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from services.detection import execution as runner

_CHECK = {
    "provider": "gcp",
    "command": "kubectl get pods -n checkout --no-headers | grep -c CrashLoopBackOff",
    "assertion": {"expect": "number", "op": "eq", "value": 0},
}


def _cloud_exec_returning(monkeypatch, payload):
    import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool
    import utils.cloud.cloud_utils as cloud_utils

    calls = []

    def fake_cloud_exec(provider, command, **kwargs):
        calls.append((provider, command, kwargs))
        return payload if isinstance(payload, str) else json.dumps(payload)

    monkeypatch.setattr(cloud_exec_tool, "cloud_exec", fake_cloud_exec)
    monkeypatch.setattr(cloud_utils, "set_user_context", lambda **kwargs: calls.append(("context", kwargs)))
    return calls


def test_a_stored_write_command_is_never_executed(monkeypatch):
    # The row was changed after it was validated (a migration, a manual edit).
    calls = _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})
    tampered = dict(_CHECK, command="kubectl delete pods --all -n checkout")

    verdict = runner.judge(tampered, "user-1", "check-1")

    assert verdict.status == STATUS_ERROR
    assert calls == []


def test_the_command_runs_in_read_only_mode(monkeypatch):
    calls = _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})

    runner.judge(_CHECK, "user-1", "check-1")

    context = next(kwargs for name, kwargs in calls if name == "context")
    assert context["mode"] == "ask"


def test_an_onprem_check_goes_to_its_cluster_and_never_to_the_cloud_cli(monkeypatch):
    import chat.backend.agent.tools.kubectl_onprem_tool as onprem_tool

    cloud_calls = _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})
    onprem_calls = []

    def fake_onprem(command, cluster_id, **kwargs):
        onprem_calls.append((command, cluster_id))
        return json.dumps({"success": True, "output": ""})

    monkeypatch.setattr(onprem_tool, "on_prem_kubectl", fake_onprem)
    check = {
        "provider": "onprem_kubectl", "target": "cluster-7",
        "command": "kubectl get pods -n checkout --field-selector=status.phase=Failed --no-headers",
        "assertion": {"expect": "lines", "op": "eq", "value": 0},
    }

    assert runner.judge(check, "user-1", "check-1").status == STATUS_PASS
    assert onprem_calls == [(check["command"], "cluster-7")]
    assert [c for c in cloud_calls if c[0] != "context"] == []


def test_the_judge_exemption_matches_what_each_executor_gates():
    # The exemption is bound to one exact string. If it is not the string the
    # executor hands the gate, every scheduled run is blocked.
    assert runner.gated_form("onprem_kubectl", "kubectl get pods -A") == "kubectl get pods -A"
    assert runner.gated_form("onprem_kubectl", "get pods -A") == "kubectl get pods -A"
    assert runner.gated_form("gcp", "compute instances list") == "gcloud compute instances list"


def test_healthy_and_unhealthy_output(monkeypatch):
    _cloud_exec_returning(monkeypatch, {"success": True, "output": "0\n"})
    assert runner.judge(_CHECK, "user-1", "check-1").status == STATUS_PASS

    _cloud_exec_returning(monkeypatch, {"success": True, "output": "2\n"})
    verdict = runner.judge(_CHECK, "user-1", "check-1")
    assert verdict.status == STATUS_FAIL
    assert verdict.observed == "2"


@pytest.mark.parametrize("payload", [
    {"success": False, "error": "Failed to setup GCP environment", "output": "0"},
    {"success": False, "code": "POLICY_DENIED", "error": "Command blocked by org policy"},
    "not json",
    [],
])
def test_a_command_that_did_not_run_is_an_error_even_if_it_carries_output(monkeypatch, payload):
    # Lost access must not look like "zero crashlooping pods".
    _cloud_exec_returning(monkeypatch, payload)
    verdict = runner.judge(_CHECK, "user-1", "check-1")
    assert verdict.status == STATUS_ERROR
    # Marked as not having run: this, not unreadable output, is what "Aurora
    # has lost access" is counted from.
    assert not verdict.ran


def test_output_that_ran_but_cannot_be_read_does_not_look_like_lost_access(monkeypatch):
    _cloud_exec_returning(monkeypatch, {"success": True, "output": "three pods"})
    verdict = runner.judge(_CHECK, "user-1", "check-1")
    assert verdict.status == STATUS_ERROR
    assert verdict.ran


def test_an_exception_while_executing_is_an_error(monkeypatch):
    import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool
    import utils.cloud.cloud_utils as cloud_utils

    def boom(*args, **kwargs):
        raise RuntimeError("vault unreachable")

    monkeypatch.setattr(cloud_exec_tool, "cloud_exec", boom)
    monkeypatch.setattr(cloud_utils, "set_user_context", lambda **kwargs: None)

    assert runner.judge(_CHECK, "user-1", "check-1").status == STATUS_ERROR


def test_a_command_that_ran_and_failed_is_not_counted_as_lost_access():
    from services.detection.execution import _ran_and_failed

    ran = {"success": False, "final_command": "kubectl get deploy nope", "return_code": 1,
           "chat_output": 'Error from server (NotFound): deployments.apps "nope" not found'}
    assert _ran_and_failed(ran)
    # Turned away by the provider: that is what losing access looks like.
    assert not _ran_and_failed(dict(ran, chat_output="Error from server (Forbidden): pods is forbidden"))
    assert not _ran_and_failed(dict(ran, chat_output="Unable to locate credentials"))
    # A resource whose name is a word an access error would use is still a missing resource.
    named_login = {"success": False, "final_command": "kubectl get deploy login", "return_code": 1,
                   "chat_output": '$ kubectl get deploy login\nError from server (NotFound): deployments.apps "login" not found'}
    assert _ran_and_failed(named_login)
    assert not _ran_and_failed(dict(ran, chat_output="error: You must be logged in to the server (Unauthorized)"))
    assert not _ran_and_failed(dict(ran, chat_output="An error occurred (ExpiredToken): the security token included in the request is expired"))
    # Never executed: a setup or gate failure has no result of a command.
    assert not _ran_and_failed({"success": False, "error": "No cluster connected", "return_code": 1})
    assert not _ran_and_failed({"success": False, "error": "blocked", "final_command": "x"})


def test_a_laptop_check_goes_to_the_laptop_with_its_whole_command(monkeypatch):
    import chat.backend.agent.tools.laptop_tool as laptop_tool

    cloud_calls = _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})
    laptop_calls = []

    def fake_laptop(command, **kwargs):
        laptop_calls.append((command, kwargs))
        return json.dumps({"success": True, "output": "3"})

    monkeypatch.setattr(laptop_tool, "laptop_exec", fake_laptop)
    check = {
        "provider": "laptop", "target": "",
        "command": "aws ecs list-clusters --profile work --query 'length(clusterArns)'",
        "assertion": {"expect": "number", "op": "gte", "value": 1},
    }

    verdict = runner.judge(check, "user-1", "check-1")

    assert verdict.status == STATUS_PASS
    assert laptop_calls[0][0] == check["command"]
    assert [call for call in cloud_calls if call[0] != "context"] == []


def test_a_laptop_check_is_held_to_the_laptop_rule_not_the_server_one(monkeypatch):
    import chat.backend.agent.tools.laptop_tool as laptop_tool

    called = []
    monkeypatch.setattr(laptop_tool, "laptop_exec", lambda *a, **k: called.append(a) or "{}")
    _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})
    # A pipe is a read for the server's executors and is refused for a laptop.
    piped = {
        "provider": "laptop", "target": "",
        "command": "kubectl get pods -A --no-headers | grep -c CrashLoopBackOff",
        "assertion": {"expect": "number", "op": "eq", "value": 0},
    }

    verdict = runner.judge(piped, "user-1", "check-1")

    assert verdict.status == STATUS_ERROR
    assert "no shell" in verdict.detail
    assert called == []


def test_a_laptop_command_is_gated_exactly_as_written():
    assert runner.gated_form("laptop", " gh run list --repo acme/api ") == "gh run list --repo acme/api"
    assert runner.read_only_rejection("laptop", "gh run list --repo acme/api") == ""
    assert runner.read_only_rejection("aws", "kubectl get pods | grep -c x") == ""
    assert runner.read_only_rejection("laptop", "kubectl get pods | grep -c x") != ""


def test_gcp_run_read_is_accepted_for_a_check():
    """A check's command is stored without its CLI name. Judged that way,
    `run services list` leads with the verb `run` and no Cloud Run read could
    ever be saved as a check."""
    assert runner.read_only_rejection("gcp", "run services list --region us-central1") == ""
    assert runner.read_only_rejection("gcp", "gcloud run services describe svc") == ""
    assert runner.read_only_rejection("gcp", "run deploy svc --image i") != ""
    assert runner.read_only_rejection("gcp", "compute instances delete vm") != ""


@pytest.mark.parametrize("provider, command", [
    ("onprem_kubectl", "get pods --server=https://elsewhere.example --insecure-skip-tls-verify"),
    ("onprem_kubectl", "kubectl -s https://elsewhere.example get pods"),
    ("onprem_kubectl", "get pods -shttps://elsewhere.example"),
    ("onprem_kubectl", "get pods -As https://elsewhere.example"),
    ("onprem_kubectl", "get pods -Ashttps://elsewhere.example"),
    ("onprem_kubectl", "get pods --token abc"),
    ("aws", "'kubectl' get pods -s https://elsewhere.example"),
    # The cluster agent splits on whitespace and keeps quotes: one word to a shell, three to it.
    ("onprem_kubectl", "get pods -l 'x --server=https://elsewhere.example y'"),
    ("aws", "kubectl get pods | grep x --certificate-authority=/tmp/ca.pem"),
    ("aws", "ec2 describe-security-groups --endpoint-url https://elsewhere.example"),
])
def test_a_check_cannot_choose_the_endpoint_login_or_tls_it_runs_with(provider, command):
    # Unattended, with the cluster agent's or the cloud's credential: pointed elsewhere, it hands it over.
    assert "is refused: a check runs against the endpoint and login" in runner.read_only_rejection(provider, command)


def test_a_quoted_pipe_does_not_end_what_is_looked_at():
    assert runner.read_only_rejection("onprem_kubectl", "get pods '|' --server=https://elsewhere.example") != ""
    assert runner._target_flag("kubectl get pods '|' --server=https://elsewhere.example") == "--server"


def test_a_kubectl_check_may_pick_a_namespace_context_selector_and_filter():
    assert runner.read_only_rejection("onprem_kubectl", "get pods -nprod -l app=svc --context c1 -A") == ""
    assert runner.read_only_rejection("aws", "kubectl get pods -o name | grep -vc Running") == ""
    # To az, -s is --subscription.
    assert runner.read_only_rejection("azure", "vm list -s sub-1 -o tsv") == ""


def test_a_laptop_with_no_room_puts_the_run_off_instead_of_failing_it(monkeypatch):
    import chat.backend.agent.tools.laptop_tool as laptop_tool

    monkeypatch.setattr(laptop_tool, "laptop_exec", lambda command, **kwargs: json.dumps({
        "success": False, "code": "LAPTOP_BUSY", "error": "the laptop is busy", "return_code": 1,
    }))
    check = {
        "provider": "laptop", "target": "",
        "command": "aws ecs list-clusters --profile work --query 'length(clusterArns)'",
        "assertion": {"expect": "number", "op": "gte", "value": 1},
    }

    verdict = runner.judge(check, "user-1", "check-1")

    assert verdict.deferred is True and verdict.ran is False

    # Any other refusal is a run that could not happen, and is recorded as one.
    monkeypatch.setattr(laptop_tool, "laptop_exec", lambda command, **kwargs: json.dumps({
        "success": False, "code": "LAPTOP_OFFLINE", "error": "no laptop is online", "return_code": 1,
    }))
    assert runner.judge(check, "user-1", "check-1").deferred is False


def _runner_with_task_bodies(monkeypatch):
    """A copy of services.detection.runner whose tasks can be called.

    Where Celery is not installed (CI) it is stubbed, and @celery_app.task
    replaces run_check with a mock that does nothing when called. This copy is
    loaded with a decorator that keeps the function.
    """
    import importlib
    import importlib.util
    from types import SimpleNamespace

    import celery_config

    def keep_body(*_args, **_kwargs):
        return lambda function: SimpleNamespace(run=function)

    monkeypatch.setattr(celery_config.celery_app, "task", keep_body)
    source = importlib.import_module("services.detection.runner")
    spec = importlib.util.spec_from_file_location("services.detection.runner_under_test", source.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_run_that_was_put_off_leaves_no_record_and_gives_its_claim_back(monkeypatch):
    import contextlib

    from services.detection.assertion import Verdict

    tick = _runner_with_task_bodies(monkeypatch)

    class Connection:
        commits = 0

        def commit(self):
            self.commits += 1

    conn, calls = Connection(), []

    @contextlib.contextmanager
    def cursor(user_id, org_id):
        yield object(), conn

    check = {"provider": "laptop", "created_by": "user-1", "revision": 3}
    monkeypatch.setattr(tick, "checks_enabled", lambda: True)
    monkeypatch.setattr(tick, "_org_cursor", cursor)
    monkeypatch.setattr(tick, "get_runnable_check", lambda cur, check_id: check)
    monkeypatch.setattr(tick, "_org_of", lambda cur, user_id: "org-1")
    monkeypatch.setattr(tick, "_laptop_online", lambda user_id, org_id: True)
    monkeypatch.setattr(tick, "judge", lambda *args: Verdict(STATUS_ERROR, ran=False, deferred=True))
    monkeypatch.setattr(tick, "put_off", lambda cur, check_id, claim: calls.append(("put_off", check_id, claim)))
    monkeypatch.setattr(tick, "record_result", lambda *args, **kwargs: calls.append(("recorded",)))

    tick.run_check.run("check-1", "org-1", "user-1", "claim-1")

    assert calls == [("put_off", "check-1", "claim-1")]
    assert conn.commits == 1


def _released_pods(monkeypatch):
    import utils.tools.tool_executor as tool_executor

    released = []

    class Executor:
        def release_pod(self, user_id, session_id):
            released.append((user_id, session_id))

    monkeypatch.setattr(tool_executor, "get_tool_executor", lambda: Executor())
    return released


def test_a_run_gives_its_terminal_pod_back_even_when_the_command_blows_up(monkeypatch):
    # A check's session is its own. A pod left behind is one pod per check, held
    # for as long as the check keeps running more often than the idle timeout.
    import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool

    monkeypatch.setenv("ENABLE_POD_ISOLATION", "true")
    released = _released_pods(monkeypatch)
    _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})

    runner.judge(_CHECK, "user-1", "check-1")
    assert released == [("user-1", "detection-check-check-1")]

    def boom(*args, **kwargs):
        raise RuntimeError("cloud call failed")

    monkeypatch.setattr(cloud_exec_tool, "cloud_exec", boom)
    runner.judge(_CHECK, "user-1", "check-2")
    assert released[-1] == ("user-1", "detection-check-check-2")


def test_checks_run_under_one_id_with_keep_pod_share_one_pod_given_back_once(monkeypatch):
    # A monitor's checks: one pod per heartbeat, not one per check.
    from services.detection import execution

    monkeypatch.setenv("ENABLE_POD_ISOLATION", "true")
    released = _released_pods(monkeypatch)
    calls = _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})

    for _ in range(3):
        execution.judge(_CHECK, "user-1", "monitor-a1", keep_pod=True)
    assert released == []
    ran = [call for call in calls if call[0] != "context"]
    assert len(ran) == 3
    assert {kwargs["session_id"] for _p, _c, kwargs in ran} == {"detection-check-monitor-a1"}

    execution.release_pod("user-1", "monitor-a1")
    assert released == [("user-1", "detection-check-monitor-a1")]


def test_no_pod_is_looked_for_when_commands_do_not_run_in_pods(monkeypatch):
    monkeypatch.setenv("ENABLE_POD_ISOLATION", "false")
    released = _released_pods(monkeypatch)
    _cloud_exec_returning(monkeypatch, {"success": True, "output": "0"})

    runner.judge(_CHECK, "user-1", "check-1")
    assert released == []
