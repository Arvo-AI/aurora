"""The pod spec the terminal pod manager sends to Kubernetes.

With pod isolation on, every command runs in a pod built here. Two fields
decided whether that pod could start at all on a real cluster, and both were
set in a way that only worked on a hand-prepared local one:

- the pull policy was "Never", so a node that had not been given the image by
  hand could not start the pod;
- the chart's default TERMINAL_RUNTIME_CLASS="" was sent as an empty runtime
  class name, which the API server rejects.
"""

import os
import sys
from unittest.mock import MagicMock

import pytest

# Ensure server/ is on sys.path
_server_dir = os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)
if os.path.abspath(_server_dir) not in sys.path:
    sys.path.insert(0, os.path.abspath(_server_dir))

from utils.terminal import terminal_pod_manager as tpm


@pytest.fixture
def manager(monkeypatch):
    """A manager with the Kubernetes client replaced, and no cluster connection."""
    monkeypatch.setattr(tpm, "client", MagicMock())
    monkeypatch.delenv("TERMINAL_RUNTIME_CLASS", raising=False)
    monkeypatch.delenv("USE_UNTRUSTED_NODES", raising=False)
    built = object.__new__(tpm.TerminalPodManager)
    built.namespace = "untrusted"
    built.image = "registry.example/aurora-server:1.2.3"
    built.pod_ttl_seconds = 3600
    return built


def _container_and_pod_kwargs(manager):
    manager._create_pod_spec("terminal-conv-abc12345", "user-1", "session-1", [])
    return tpm.client.V1Container.call_args.kwargs, tpm.client.V1PodSpec.call_args.kwargs


def test_a_node_without_the_image_can_pull_it(manager):
    container, _ = _container_and_pod_kwargs(manager)
    assert container["image"] == "registry.example/aurora-server:1.2.3"
    assert container["image_pull_policy"] == "IfNotPresent"


@pytest.mark.parametrize("configured", [None, ""])
def test_no_runtime_class_is_sent_when_none_is_configured(manager, monkeypatch, configured):
    if configured is not None:
        monkeypatch.setenv("TERMINAL_RUNTIME_CLASS", configured)
    _, pod = _container_and_pod_kwargs(manager)
    assert pod["runtime_class_name"] is None


def test_a_configured_runtime_class_is_sent(manager, monkeypatch):
    monkeypatch.setenv("TERMINAL_RUNTIME_CLASS", "gvisor")
    _, pod = _container_and_pod_kwargs(manager)
    assert pod["runtime_class_name"] == "gvisor"


def test_the_terminal_pod_never_gets_a_service_account_token(manager):
    _, pod = _container_and_pod_kwargs(manager)
    assert pod["automount_service_account_token"] is False


def test_pod_env_clears_pythonpath():
    """The pod runs the server image, whose PYTHONPATH=/app puts Aurora's
    `utils` package ahead of the one `bq` ships, and `bq` then fails to start
    any command that reaches the API."""
    env = tpm._pod_environment("user-1", "session-1")

    assert env["PYTHONPATH"] == ""
    assert (env["USER_ID"], env["SESSION_ID"]) == ("user-1", "session-1")
    assert env["HOME"] == "/home/appuser"


def test_pod_env_takes_the_callers_variables():
    env = tpm._pod_environment("user-1", "session-1", {"AWS_REGION": "eu-west-1"})

    assert env["AWS_REGION"] == "eu-west-1"
    assert env["PYTHONPATH"] == ""


def test_a_session_can_give_its_pod_back_without_waiting_for_the_idle_cleanup(monkeypatch):
    from utils.tools import tool_executor

    class ApiException(Exception):
        def __init__(self, status):
            self.status = status

    monkeypatch.setattr(tool_executor, "ApiException", ApiException)
    executor = object.__new__(tool_executor.ToolExecutor)
    executor.namespace = "untrusted"
    executor.core_v1 = MagicMock()
    executor.pod_manager = MagicMock()
    executor.pod_manager.generate_pod_name.return_value = "terminal-conv-abc12345"

    executor.pod_manager.read_owned_pod.return_value.metadata.uid = "pod-uid"
    executor.release_pod("user-1", "session-1")
    executor.core_v1.delete_namespaced_pod.assert_called_once_with(
        "terminal-conv-abc12345", "untrusted", body={"gracePeriodSeconds": 0, "preconditions": {"uid": "pod-uid"}}
    )

    # A pod that is already gone is not an error; anything else is.
    executor.core_v1.delete_namespaced_pod.side_effect = ApiException(404)
    executor.release_pod("user-1", "session-1")
    executor.core_v1.delete_namespaced_pod.side_effect = ApiException(403)
    with pytest.raises(ApiException):
        executor.release_pod("user-1", "session-1")
