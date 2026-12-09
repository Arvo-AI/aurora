"""Kubeconfig upload is off unless the operator turns it on, and it needs terminal pods."""
import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

SERVER = Path(__file__).resolve().parents[2]
REPO = SERVER.parent


@pytest.mark.parametrize(("flag", "isolation", "expected"), [
    (None, "true", False), ("false", "true", False), ("", "true", False), ("1", "true", False),
    ("true", "true", True), (" TRUE ", "true", True),
    ("true", "false", False), ("true", "", False),
])
def test_upload_is_on_only_with_the_flag_and_pod_isolation(monkeypatch, flag, isolation, expected):
    from utils.kubectl.uploaded_config import upload_enabled
    if flag is None:
        monkeypatch.delenv("KUBECONFIG_UPLOAD_ENABLED", raising=False)
    else:
        monkeypatch.setenv("KUBECONFIG_UPLOAD_ENABLED", flag)
    monkeypatch.setenv("ENABLE_POD_ISOLATION", isolation)
    assert upload_enabled() is expected


def test_every_deployment_file_carries_the_flag_off():
    import yaml
    for name in ("docker-compose.yaml", "docker-compose.prod-local.yml", "docker-compose.airtight.yml"):
        assert "KUBECONFIG_UPLOAD_ENABLED: ${KUBECONFIG_UPLOAD_ENABLED:-false}" in (REPO / name).read_text(), name
    assert "\nKUBECONFIG_UPLOAD_ENABLED=false\n" in (REPO / ".env.example").read_text()
    chart = REPO / "deploy/helm/aurora/values.yaml"
    if chart.is_file():   # the chart is not part of the server image
        assert yaml.safe_load(chart.read_text())["config"]["KUBECONFIG_UPLOAD_ENABLED"] == "false"


def test_the_upload_routes_are_registered_only_behind_the_flag():
    source = (SERVER / "main_compute.py").read_text()
    registration = source[source.index("# --- Kubeconfig Upload Routes"):source.index("# --- MCP API Token Routes ---")]
    assert re.search(r"if _kubeconfig_upload_enabled\(\):\n    from routes\.kubeconfig\.kubeconfig_routes import kubeconfig_bp\n"
                     r"    app\.register_blueprint\(kubeconfig_bp\)", registration)
    assert source.count("kubeconfig_bp") == 2


def test_every_reader_of_saved_kubeconfigs_checks_the_flag():
    """The cluster list, the kubectl tool, connector status, discovery and command dispatch skip them when off."""
    readers = {str(p.relative_to(SERVER)) for p in SERVER.rglob("*.py")
               if "tests" not in p.parts and "kubeconfig_clusters" in p.read_text(errors="replace")}
    assert readers == {
        "chat/backend/agent/tools/kubectl_onprem_tool.py", "chat/backend/agent/tools/list_clusters_tool.py",
        "routes/connector_status.py", "routes/kubeconfig/kubeconfig_routes.py", "services/discovery/tasks.py",
        "utils/db/db_utils.py", "utils/internal/api_handler.py",
    }
    for name in readers - {"utils/db/db_utils.py", "routes/kubeconfig/kubeconfig_routes.py"}:
        assert "upload_enabled()" in (SERVER / name).read_text(), name


@pytest.mark.parametrize("enabled", [False, True])
def test_a_command_reaches_a_saved_kubeconfig_only_with_the_flag_on(monkeypatch, enabled):
    import sys
    handler_stub = MagicMock()
    handler_stub.get_agent_websocket_by_cluster.return_value = None
    monkeypatch.setitem(sys.modules, "websockets", MagicMock())
    monkeypatch.setitem(sys.modules, "utils.kubectl.agent_ws_handler", handler_stub)
    from utils.internal import api_handler
    from utils.kubectl import uploaded_config
    monkeypatch.setattr(uploaded_config, "upload_enabled", lambda: enabled)
    lookup = MagicMock(return_value={"yaml": "{}", "context_name": "sample"})
    run = AsyncMock(return_value={"success": True, "output": "ok", "return_code": 0})
    sent = AsyncMock()
    monkeypatch.setattr(api_handler, "_get_kubeconfig_for_cluster", lookup)
    monkeypatch.setattr(api_handler, "_execute_kubectl_with_kubeconfig", run)
    monkeypatch.setattr(api_handler, "_send_json_response", sent)
    monkeypatch.delenv("INTERNAL_API_SECRET", raising=False)
    body = b'{"user_id": "u-1", "cluster_id": "kubeconfig-abc", "command": "get pods"}'
    asyncio.run(api_handler._handle_kubectl_execute({}, body, MagicMock()))
    reply = sent.call_args.args[1]
    assert lookup.called is enabled and run.called is enabled
    assert reply["success"] is enabled
