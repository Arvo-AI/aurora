import ipaddress
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

CHART = Path(__file__).resolve().parents[3] / "deploy/helm/aurora"


def test_dns_is_scoped_and_sensitive_networks_excluded():
    helm = shutil.which("helm")
    if not helm: pytest.skip("Helm is required for this rendered-policy test")
    output = subprocess.check_output([helm, "template", "test", str(CHART), "-s", "templates/pod-isolation.yaml",
        "--set-string", "secrets.app.existingSecret=fixture-app", "--set-string", "secrets.websocket.existingSecret=fixture-chat"])
    policy, = [d for d in yaml.safe_load_all(output) if d and d["kind"] == "NetworkPolicy"]
    rules = policy["spec"]["egress"]
    dns, = [r for r in rules if any("podSelector" in peer for peer in r.get("to", []))]
    assert dns["to"] == [{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"kube-system"}},
                          "podSelector":{"matchLabels":{"k8s-app":"kube-dns"}}}]
    assert {(p["protocol"],p["port"]) for p in dns["ports"]} == {("UDP",53),("TCP",53)}
    assert all(rule.get("to") for rule in rules)
    internet, = [r for r in rules if any("ipBlock" in peer for peer in r["to"])]
    block, = [peer["ipBlock"] for peer in internet["to"]]
    excluded = [ipaddress.ip_network(cidr) for cidr in block["except"]]
    assert ipaddress.ip_network(block["cidr"]) == ipaddress.ip_network("0.0.0.0/0")
    for cidr in ["10.0.0.0/8","172.16.0.0/12","192.168.0.0/16","169.254.0.0/16","100.64.0.0/10"]:
        assert any(ipaddress.ip_network(cidr).subnet_of(n) for n in excluded)
    for protocol in ("TCP","UDP"):
        intervals = [(p["port"],p.get("endPort",p["port"])) for p in internet["ports"] if p["protocol"]==protocol]
        assert sorted(intervals) == [(1,52),(54,65535)]
