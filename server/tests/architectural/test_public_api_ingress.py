import ast
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

CHART = Path(__file__).resolve().parents[3] / "deploy/helm/aurora"


def render(*options, success=True):
    helm = shutil.which("helm")
    if not helm: pytest.skip("The ingress contract requires Helm")
    cmd = [helm,"template","fixture",str(CHART),"--set-string","secrets.app.existingSecret=fixture-app",
           "--set-string","secrets.websocket.existingSecret=fixture-chat",*options]
    proc = subprocess.run(cmd,capture_output=True,text=True)
    if not success:
        assert proc.returncode, "Unsafe ingress override rendered"
        return []
    assert proc.returncode == 0, proc.stderr
    return [d for d in yaml.safe_load_all(proc.stdout) if d and d["kind"]=="Ingress"]


@pytest.mark.parametrize("publish",[False,True])
def test_api_host_routes_and_mcp_are_bounded(publish):
    docs=render("--set","ingress.publishMcp="+str(publish).lower(),"--set-string","ingress.hosts.mcp=mcp.fixture.test")
    api={}; mcp=set()
    for d in docs:
        for rule in d["spec"]["rules"]:
            for item in rule["http"]["paths"]:
                target=item["backend"]["service"]["name"].rsplit("-",1)[-1]
                if rule["host"]=="api.aurora.example.com":
                    api[(item["path"],item["pathType"])]=target
                    if "webhook" in item["path"] or "callback" in item["path"]:
                        # Requests to webhooks and callbacks stay in the ingress access log.
                        assert "nginx.ingress.kubernetes.io/enable-access-log" not in d["metadata"].get("annotations", {})
                if rule["host"]=="mcp.fixture.test":
                    mcp.add((item["path"],item["pathType"]))
    assert ("/","Prefix") not in api
    for item in [("/health","Exact"),("/aws/setup-role","Exact"),("/slack/callback","Exact"),
                 ("/api/auth/saml/acs","Prefix"),("/aws/cloudwatch/webhook","Prefix"),("/datadog/webhook","Prefix")]:
        assert api.get(item)=="server"
    for path in ["/health/readiness","/api/auth/login","/chat_api/sessions","/api/credentials","/cli/v1","/datadog/webhook-url"]:
        assert not any(path==p or (kind=="Prefix" and path.startswith(p.rstrip("/")+"/")) for p,kind in api)
    expected={("/mcp","Exact"),("/mcp/","Exact"),("/v1","Prefix")} if publish else set()
    assert {k for k,v in api.items() if v=="mcp"}==mcp==expected


def test_additional_server_routes_cannot_publish_a_catchall():
    render("--set-json",'ingress.additional=[{"name":"alternate","rules":[{"host":"alt.fixture.test",'
           '"http":{"paths":[{"path":"/","pathType":"Prefix","backend":{"service":"fixture-aurora-oss-server","port":5080}}]}}]}]',success=False)

def test_each_public_path_matches_an_application_handler():
    source = CHART.parents[2] / "server" / "routes"
    contract = yaml.safe_load((CHART / "files/public-api-routes.yaml").read_text())
    patterns = set()
    for file in source.rglob("*.py"):
        relative = file.relative_to(source)
        group = relative.parts[0]
        if group.endswith(".py"):
            base = {"health_routes.py": "/health", "sso_routes.py": "/api/auth/saml",
                    "text_inbound.py": ""}.get(group)
            if base is None:
                continue
        else:
            base = {"aws": "", "azure": "", "gcp": "", "ovh": "/ovh_api",
                    "google_chat": "/google-chat"}.get(group, "/" + group)
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in {"route","get","post"} and dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    patterns.add(base + dec.args[0].value)
    for path in [*contract["publicExact"], *contract["callbackExact"]]:
        assert path in patterns or (path == "/health" and "/health/" in patterns), path
    for path in contract["callbackPrefix"]:
        descendants = {p[len(path)+1:] for p in patterns if p.startswith(path + "/")}
        assert descendants and all(t.startswith("<") and t.endswith(">") and "/" not in t and ":" not in t
                                   for t in descendants), path


def test_maintenance_annotations_and_tls_cover_all_api_rules():
    docs=render("--set-json",'ingress.annotations={"nginx.ingress.kubernetes.io/server-snippet":"return 503;"}',
                "--set","ingress.tls.enabled=true","--set-string","ingress.tls.secretName=fixture-tls")
    api_docs=[d for d in docs if any(r["host"]=="api.aurora.example.com" for r in d["spec"]["rules"])]
    assert len(api_docs)==2
    for doc in api_docs:
        assert doc["metadata"]["annotations"]["nginx.ingress.kubernetes.io/server-snippet"]=="return 503;"
        assert any(t["secretName"]=="fixture-tls" and any(h=="api.aurora.example.com" for h in t["hosts"]) for t in doc["spec"]["tls"])


@pytest.mark.parametrize("off", [("--set", "ingress.restrictApiPaths=false"), ("--set-string", "ingress.restrictApiPaths=false")])
def test_turning_the_path_list_off_restores_the_earlier_ingress(off):
    """One setting keeps an install on the ingress it had: no path list, no host, annotation or additional-rule checks."""
    docs = render(*off, "--set-string", "ingress.hosts.mcp=mcp.fixture.test",
                  "--set-string", "ingress.hosts.frontend=api.aurora.example.com",
                  "--set-json", 'ingress.annotations={"nginx.ingress.kubernetes.io/use-regex":"true"}',
                  "--set-json", 'ingress.additional=[{"name":"alternate","rules":[{"host":"alt.fixture.test",'
                  '"http":{"paths":[{"path":"/","backend":{"service":"fixture-aurora-oss-server","port":5080}}]}}]}]')
    names = {d["metadata"]["name"] for d in docs}
    assert "fixture-aurora-oss-callbacks" not in names and "fixture-aurora-oss-alternate" in names
    main = next(d for d in docs if d["metadata"]["name"] == "fixture-aurora-oss-ingress")
    routed = {(rule["host"], item["path"], item["pathType"], item["backend"]["service"]["name"].rsplit("-", 1)[-1])
              for rule in main["spec"]["rules"] for item in rule["http"]["paths"]}
    assert ("api.aurora.example.com", "/", "Prefix", "server") in routed
    assert ("api.aurora.example.com", "/mcp", "Prefix", "mcp") in routed
    assert ("mcp.fixture.test", "/", "Prefix", "mcp") in routed
    assert not any(kind == "Exact" for _, _, kind, _ in routed)
    alternate = next(d for d in docs if d["metadata"]["name"] == "fixture-aurora-oss-alternate")
    assert "annotations" not in alternate["metadata"] and "ingressClassName" not in alternate["spec"]


def test_the_path_list_is_on_unless_turned_off():
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["ingress"]["restrictApiPaths"] is True
    # MCP clients outside the cluster keep working after an upgrade.
    assert values["ingress"]["publishMcp"] is True
    render("--set-string", "ingress.hosts.frontend=api.aurora.example.com", success=False)
