"""Pod isolation: the chart has to let every service that runs commands reach terminal pods.

With ENABLE_POD_ISOLATION=true there is no fallback to running a command in the
service's own container, so a service the chart forgot cannot run commands at
all. The chart is not rendered in CI, so these read the templates as text.

Three services run commands: the server, the chatbot, and the celery worker
(background investigations, and the idle-pod cleanup task).
"""

import re
from pathlib import Path

import pytest

_TEMPLATES = Path(__file__).resolve().parents[3] / "deploy" / "helm" / "aurora" / "templates"

# The chart is not part of the server image, where this suite also runs.
pytestmark = pytest.mark.skipif(not _TEMPLATES.is_dir(), reason="Helm chart not present")

_ISOLATION_ON = '{{ eq .Values.config.ENABLE_POD_ISOLATION "true" }}'

# service account suffix -> deployment template
_COMMAND_RUNNERS = {
    "server": "server-deployment.yaml",
    "chatbot": "chatbot-deployment.yaml",
    "celery-worker": "celery-worker-deployment.yaml",
}


def _read(name: str) -> str:
    return (_TEMPLATES / name).read_text()


def _role_verbs(resource: str) -> set:
    rule = re.search(
        r'resources:\s*\["' + re.escape(resource) + r'"\]\s*\n\s*verbs:\s*\[([^\]]*)\]',
        _read("pod-isolation.yaml"),
    )
    assert rule, f"no rule for {resource} in pod-isolation.yaml"
    return set(re.findall(r'"([a-z]+)"', rule.group(1)))


@pytest.mark.parametrize("service", sorted(_COMMAND_RUNNERS))
def test_service_is_bound_to_the_terminal_role(service):
    subject = (
        r'kind: ServiceAccount\s*\n\s*name: \{\{ include "aurora\.fullname" \. \}\}-'
        + re.escape(service)
        + r"\s*\n\s*namespace: \{\{ \.Release\.Namespace \}\}"
    )
    assert re.search(subject, _read("pod-isolation.yaml")), (
        f"{service} runs commands but has no RoleBinding to the terminal-manager role"
    )


@pytest.mark.parametrize("service", sorted(_COMMAND_RUNNERS))
def test_service_gets_its_token_when_isolation_is_on(service):
    deployment = _read(_COMMAND_RUNNERS[service])
    assert f"automountServiceAccountToken: {_ISOLATION_ON}" in deployment, (
        f"{service} cannot reach the Kubernetes API with isolation on"
    )


def test_exec_is_allowed_the_way_the_code_opens_it():
    # The Python client opens exec as a WebSocket GET ("get"); newer API servers
    # also check "create" for it.
    assert {"get", "create"} <= _role_verbs("pods/exec")


def test_pods_can_be_annotated_with_their_last_activity():
    # tool_executor patches last-activity-at after each command; the idle
    # cleanup reads it.
    assert {"create", "get", "list", "patch", "delete"} <= _role_verbs("pods")


def test_an_empty_terminal_image_resolves_to_the_server_image():
    configmap = _read("configmap.yaml")
    assert re.search(
        r'TERMINAL_IMAGE: \{\{ default \(include "aurora\.image" \(dict "image" "server" "global" \$\)\) '
        r"\.Values\.config\.TERMINAL_IMAGE \| quote \}\}",
        configmap,
    )
    # ...and the generic loop must not write the raw (possibly empty) value again.
    loop = re.search(r"if not \(has \$key \(list ([^\n]*)", configmap)
    assert loop and '"TERMINAL_IMAGE"' in loop.group(1)


def test_terminal_pods_are_allowed_to_reach_the_cluster_dns_by_name():
    # A port-only DNS rule is not enough everywhere: on EKS with the VPC CNI
    # policy engine the private-range exclusion wins over it, the cluster DNS
    # address is inside that range, and no hostname resolves in the pod.
    policy = _read("pod-isolation.yaml").split("kind: NetworkPolicy", 1)[1].split("\n---", 1)[0]
    dns_rule = policy.split("ipBlock", 1)[0]
    assert "kubernetes.io/metadata.name: kube-system" in dns_rule
    assert "k8s-app: kube-dns" in dns_rule
