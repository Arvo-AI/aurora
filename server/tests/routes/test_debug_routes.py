"""The release must not register either retired credential diagnostic."""
import ast
from pathlib import Path


def test_retired_request_diagnostics_have_no_registered_routes():
    routes = Path(__file__).resolve().parents[2] / "routes"
    retired = {"/debug/user-info", "/test-endpoint"}
    found = set()
    for module in routes.rglob("*.py"):
        for node in ast.walk(ast.parse(module.read_text())):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr in {"route", "get", "add_url_rule"} and node.args:
                path = node.args[0]
                if isinstance(path, ast.Constant) and path.value in retired:
                    found.add(path.value)
    assert not found, sorted(found)
