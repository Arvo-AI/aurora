"""Kubeconfig upload is gone: a cluster is reached only through its connected agent."""
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2]
REPO = SERVER.parent


def _sources(root, suffixes):
    skip = {"tests", "node_modules", ".next", "__pycache__"}
    return [p for p in root.rglob("*") if p.suffix in suffixes and p.is_file() and not skip & set(p.parts)]


def test_no_upload_routes_or_saved_file_runner_remain():
    assert not (SERVER / "routes" / "kubeconfig").exists()
    assert not (SERVER / "utils" / "kubectl" / "uploaded_config.py").exists()
    assert not (SERVER / "utils" / "kubectl" / "terminal_fallback.py").exists()
    assert not (REPO / "client" / "src" / "app" / "api" / "kubeconfig").exists()
    assert "kubeconfig" not in (SERVER / "main_compute.py").read_text().lower()
    assert "kubeconfig" not in (SERVER / "utils" / "internal" / "api_handler.py").read_text().lower()


def test_nothing_reads_saved_kubeconfig_clusters():
    """The table stays for existing installs. Only its schema definition may name it."""
    readers = [str(p.relative_to(SERVER)) for p in _sources(SERVER, {".py"})
               if "kubeconfig_clusters" in p.read_text(errors="replace")]
    assert readers == ["utils/db/db_utils.py"]


def test_the_website_has_no_upload_path():
    hits = [str(p.relative_to(REPO)) for p in _sources(REPO / "client" / "src", {".ts", ".tsx"})
            if "kubeconfig" in p.read_text(errors="replace").lower()]
    assert hits == []
