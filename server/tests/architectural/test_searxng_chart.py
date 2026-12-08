from pathlib import Path
import secrets
import shutil
import subprocess

import pytest
import yaml

CHART = Path(__file__).resolve().parents[3] / "deploy/helm/aurora"


def render(template, *options):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("Helm CLI is required for rendered chart assertions")
    output = subprocess.check_output([helm, "template", "test", str(CHART), "-s", "templates/" + template,
                                      "--set-string", "secrets.websocket.existingSecret=test-chat", "--set-string",
                                      "secrets.app.INTERNAL_API_SECRET="+secrets.token_urlsafe(32), *options])
    return [doc for doc in yaml.safe_load_all(output) if doc]


@pytest.mark.parametrize("options", [[], ["--set-string", "secrets.app.existingSecret=test-app"]])
def test_only_search_key_is_projected(options):
    deployment, = render("searxng-deployment.yaml", *options)
    pod = deployment["spec"]["template"]["spec"]
    refs = []
    for container in [*pod.get("initContainers", []), *pod["containers"]]:
        assert all("secretRef" not in source for source in container.get("envFrom", []))
        refs.extend(item["valueFrom"]["secretKeyRef"] for item in container.get("env", [])
                    if "secretKeyRef" in item.get("valueFrom", {}))
    assert [ref["key"] for ref in refs] == ["SEARXNG_SECRET"]
    if options:
        assert refs[0]["name"] == "test-app"
