"""Execute an uploaded-kubeconfig request in a fresh, credential-free terminal pod."""
import json
import shlex
import uuid
from urllib.parse import urlsplit

from kubernetes import client
from kubernetes.stream import stream

from utils.terminal.terminal_pod_manager import TerminalPodManager

# Global flags or local-file inputs must not replace the registered endpoint or its TLS/auth settings.
_BLOCKED = {"--kubeconfig", "--kuberc", "--server", "--user", "--cluster", "--context",
            "--as", "--as-group", "--as-uid", "--token", "--username", "--password",
            "--tls-server-name", "--insecure-skip-tls-verify", "--certificate-authority",
            "--client-key", "--client-certificate", "--proxy-url", "--filename", "--kustomize",
            "--raw", "--template", "--cache-dir", "--log-file", "--log-dir", "--v", "--vmodule"}
_SHORT = {"-A", "-n", "-l", "-o", "-w", "-c", "-p", "-L"}
_VERBS = {"get", "describe", "logs", "events", "top", "explain", "version", "api-resources",
          "api-versions", "auth", "diff", "wait", "rollout", "scale", "delete", "annotate",
          "label", "taint", "cordon", "uncordon", "patch", "set", "create", "expose", "autoscale"}


def command_args(command):
    args = shlex.split(command)
    if not args or args[0] not in _VERBS:
        raise ValueError("This operation requires the cluster agent")
    for arg in args[1:]:
        flag = arg.partition("=")[0].replace("_", "-")
        if (flag in _BLOCKED or (arg.startswith("-") and not arg.startswith("--") and flag not in _SHORT)
                or "\0" in arg):
            raise ValueError("This option requires the cluster agent")
    return args


# Stdin carries a single JSON line. Nothing containing credentials goes in the pod spec or exec URL.
# A clean environment selects the registered IP directly and refuses off-target HTTP redirects.
_RUN = """set -eu
umask 077
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
IFS= read -r config
printf '%s\\n' "$config" > "$dir/config"
unset config
peer=$1
shift
env -i HOME="$dir" PATH=/nonexistent KUBECTL_KUBERC=false KUBECONFIG="$dir/config" \\
    HTTPS_PROXY=http://127.0.0.1:1 HTTP_PROXY=http://127.0.0.1:1 NO_PROXY="$peer" \\
    /usr/local/bin/kubectl "$@"
"""


def run_in_terminal(user_id, argv, config, timeout):
    manager = TerminalPodManager()
    session = uuid.uuid4().hex
    name = "terminal-kubeconfig-" + session
    spec = manager._create_pod_spec(name, user_id, session, [])
    spec.spec.active_deadline_seconds = timeout + 75
    pod = manager.core_v1.create_namespaced_pod(manager.namespace, spec)
    delete = client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=pod.metadata.uid))
    try:
        if not manager.wait_for_pod_ready(name, user_id, session, uid=pod.metadata.uid, timeout_seconds=60):
            raise TimeoutError("Terminal pod did not become ready")
        peer = urlsplit(config["clusters"][0]["cluster"]["server"]).netloc
        manager.read_owned_pod(name, user_id, session, uid=pod.metadata.uid)
        ws = stream(manager.core_v1.connect_get_namespaced_pod_exec, name, manager.namespace,
                    container="terminal", command=["/bin/bash", "-c", _RUN, "kubectl", peer, *argv],
                    stdin=True, stdout=True, stderr=True, tty=False, _preload_content=False,
                    _request_timeout=timeout)
        try:
            ws.write_stdin(json.dumps(config, separators=(",", ":")) + "\n")
            ws.run_forever(timeout=timeout)
            if ws.is_open():
                return {"success": False, "error": "Cluster command timed out", "return_code": 124}
            code = ws.returncode
            return {"success": code == 0, "output": ws.read_stdout(),
                    "error": ws.read_stderr() if code else None, "return_code": code}
        finally:
            ws.close()
    finally:
        manager.core_v1.delete_namespaced_pod(name, manager.namespace, body=delete)
