"""Environment variables that reach a terminal pod over stdin, not the command line.

A pod command's environment is normally written into the command as
`export K='v'`, and that command is the argv of a Kubernetes exec: it is in the
request URL and in the pod's process list. `STDIN_ONLY` names the variables
that must never be there. These tests run the real wrapper under bash,
and check that neither the exec argv nor a log line ever holds a secret value.
"""
import logging
import shutil
import subprocess
import sys
import types
from unittest.mock import MagicMock

import pytest

from utils.terminal import stdin_env

# Shaped like a PEM so the awkward parts are covered: several lines, a final
# newline, quotes, a dollar sign, a backslash. Not a key.
SECRET = "-----BEGIN TEST BLOCK-----\nline 'one' \"two\"\n$HOME \\n `id`\n-----END TEST BLOCK-----\n"

needs_bash = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "base64", "timeout")),
    reason="bash, base64 and timeout are needed to run the wrapper",
)


def _run(command, secret_env, *, payload=None, timeout=5):
    argv = stdin_env.wrapped_argv(command, timeout)
    return subprocess.run(
        argv, input=stdin_env.stdin_payload(secret_env) if payload is None else payload,
        capture_output=True, text=True, timeout=60,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
    )


# The wrapper, under a real bash.
@needs_bash
def test_values_arrive_byte_for_byte():
    result = _run('printf "%s|%s|%s" "$A" "$B" "${C-unset}"', {"A": "1", "B": SECRET, "C": ""})
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"1|{SECRET}|"


@needs_bash
def test_the_command_cannot_read_stdin():
    # Anything after the blank line is not the command's to read.
    payload = stdin_env.stdin_payload({"A": "1"}) + "left over\n"
    result = _run("cat; echo done", {}, payload=payload)
    assert result.stdout == "done\n"


@needs_bash
def test_exit_status_and_streams_pass_through():
    result = _run("echo out; echo err >&2; exit 7", {"A": "1"})
    assert (result.returncode, result.stdout, result.stderr) == (7, "out\n", "err\n")


@needs_bash
@pytest.mark.parametrize("payload", [
    "",                         # stdin closed at once
    "A=MQ==\n",                 # closed before the blank line
    "A=not*base64\n\n",         # undecodable
    "1BAD=MQ==\n\n",            # not a variable name
])
def test_a_broken_channel_never_runs_the_command(payload, tmp_path):
    marker = tmp_path / "ran"
    result = _run(f"touch {marker}", {}, payload=payload)
    assert result.returncode == stdin_env.CHANNEL_FAILED
    # Its own one line and nothing else: bash's complaint about a bad name
    # quotes the value.
    assert result.stderr.startswith("aurora-exec: ")
    assert result.stderr.count("\n") == 1
    assert not marker.exists()


@needs_bash
def test_the_time_limit_is_enforced_inside_the_pod():
    # The exec API cannot signal a process, so the wrapper has to stop it.
    argv = stdin_env.wrapped_argv("sleep 30", 0)
    argv[-1] = "1"
    result = subprocess.run(argv, input="\n", capture_output=True, text=True, timeout=20,
                            env={"PATH": "/usr/local/bin:/usr/bin:/bin"})
    assert result.returncode == 124


# What is and is not put on the wire.
def test_wrapper_and_argv_hold_no_secret():
    argv = stdin_env.wrapped_argv("oci iam region list", 60)
    assert argv[:2] == ["/bin/bash", "-c"]
    assert argv[2] is stdin_env.WRAPPER
    # The in-pod limit outlasts the caller's 60 seconds.
    assert argv[3:] == ["aurora-exec", "oci iam region list", "65"]


def test_split_env_keeps_order_and_moves_only_the_stdin_only_keys():
    env = {"PATH": "/bin", "OCI_CLI_KEY_CONTENT": SECRET, "REGION": "r"}
    plain, secret = stdin_env.split_env(env)
    assert list(plain.items()) == [("PATH", "/bin"), ("REGION", "r")]
    assert secret == {"OCI_CLI_KEY_CONTENT": SECRET}


@pytest.mark.parametrize("name", ["1X", "A B", "A=B", "A\nB", ""])
def test_invalid_names_are_refused_without_echoing_them(name):
    with pytest.raises(ValueError) as error:
        stdin_env.stdin_payload({name: "v"})
    assert name == "" or name not in str(error.value)


# terminal_run and the executor: the secret is in stdin and nowhere else.
@pytest.fixture
def pod_mode(monkeypatch):
    """terminal_run in pod mode, and the executor call it makes."""
    from utils.terminal import terminal_run as module

    execute = MagicMock(return_value=(0, "ok", ""))
    monkeypatch.setitem(sys.modules, "utils.tools.tool_executor", types.SimpleNamespace(
        get_tool_executor=lambda: types.SimpleNamespace(execute_command=execute)))
    monkeypatch.setattr(module, "pod_isolation_enabled", lambda: True)
    monkeypatch.setattr(module, "get_user_context",
                        lambda: {"user_id": "user-1", "session_id": "session-1"})
    return module, execute


def test_terminal_run_sends_the_key_over_stdin_without_being_asked(pod_mode, caplog):
    module, execute = pod_mode
    env = {"PATH": "/usr/bin", "OCI_CLI_REGION": "us-ashburn-1", "OCI_CLI_KEY_CONTENT": SECRET}
    with caplog.at_level(logging.DEBUG):
        result = module._terminal_run("oci iam region list", env=env, trusted=True)
    assert result.returncode == 0
    execute.assert_called_once()
    call = execute.call_args.kwargs
    assert call["stdin_env"] == {"OCI_CLI_KEY_CONTENT": SECRET}
    assert call["command"] == (
        "export PATH='/usr/bin'; export OCI_CLI_REGION='us-ashburn-1'; oci iam region list"
    )
    assert "OCI_CLI_KEY_CONTENT" not in call["command"]
    assert "BEGIN TEST BLOCK" not in caplog.text
    # The caller's dict is not changed under it.
    assert "OCI_CLI_KEY_CONTENT" in env


def test_terminal_run_without_a_stdin_only_key_is_unchanged(pod_mode):
    module, execute = pod_mode
    module._terminal_run("scw instance server list", env={"A": "it's", "B": "2"}, trusted=True)
    execute.assert_called_once()
    call = execute.call_args.kwargs
    assert "stdin_env" not in call
    assert call["command"] == "export A='it'\"'\"'s'; export B='2'; scw instance server list"


def test_local_mode_closes_stdin_for_a_command_holding_a_secret(monkeypatch):
    from utils.terminal import terminal_run as module

    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(module, "pod_isolation_enabled", lambda: False)
    monkeypatch.setattr(module, "get_user_context", lambda: {})
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    env = {"PATH": "/usr/bin", "OCI_CLI_KEY_CONTENT": SECRET}
    module._terminal_run("oci iam region list", env=env, trusted=True)
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["env"] == env
    seen.clear()
    module._terminal_run("scw instance server list", env={"PATH": "/usr/bin"}, trusted=True)
    assert "stdin" not in seen


@pytest.fixture
def executor(monkeypatch):
    from utils.tools import tool_executor as module

    response = MagicMock()
    response.is_open.return_value = False
    response.read_channel.return_value = '{"status": "Success"}'
    stream = MagicMock(return_value=response)
    monkeypatch.setattr(module.k8s_stream, "stream", stream)
    built = object.__new__(module.ToolExecutor)
    built.core_v1 = MagicMock()
    built.namespace = "untrusted"
    built.pod_manager = MagicMock()
    built.pod_manager.generate_pod_name.return_value = "terminal-pod"
    built.pod_manager.read_owned_pod.return_value.status.phase = "Running"
    return built, stream, response


def test_executor_writes_the_secret_to_stdin_only(executor, caplog):
    built, stream, response = executor
    with caplog.at_level(logging.DEBUG):
        code, _out, _err = built.execute_command(
            "user-1", "session-1", "export A='1'; oci iam region list", timeout=60,
            stdin_env={"OCI_CLI_KEY_CONTENT": SECRET},
        )
    assert code == 0
    kwargs = stream.call_args.kwargs
    assert kwargs["stdin"] is True
    assert kwargs["command"] == stdin_env.wrapped_argv(
        "cd /home/appuser && export A='1'; oci iam region list", 60)
    response.write_stdin.assert_called_once_with(
        stdin_env.stdin_payload({"OCI_CLI_KEY_CONTENT": SECRET}))
    everything_on_the_wire_but_stdin = repr(stream.call_args) + caplog.text
    assert "BEGIN TEST BLOCK" not in everything_on_the_wire_but_stdin
    assert stdin_env.stdin_payload({"K": SECRET}).split("=", 1)[1].strip() \
        not in everything_on_the_wire_but_stdin


def test_executor_without_stdin_env_execs_as_before(executor):
    built, stream, response = executor
    built.execute_command("user-1", "session-1", "kubectl get pods", timeout=60)
    kwargs = stream.call_args.kwargs
    assert kwargs["stdin"] is False
    assert kwargs["command"] == ["/bin/bash", "-c", "cd /home/appuser && kubectl get pods"]
    response.write_stdin.assert_not_called()
