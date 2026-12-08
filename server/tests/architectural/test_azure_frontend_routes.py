from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "client"


def test_azure_compatibility_routes_have_fixed_destinations_and_scoped_identity():
    assert 'source: "/azure/:path*"' not in (ROOT / "next.config.ts").read_text()
    source = (ROOT / "src/app/azure/[action]/route.ts").read_text()
    for path in ("setup-script", "setup-script-ps1", "login", "clusters", "fetch_data"):
        assert f"'/azure/{path}'" in source
    assert "forwardRequest" in source and "forwardPublicRequest" in source
    assert "request.headers" not in source


def test_subscription_refresh_reaches_its_registered_backend_route():
    source = (ROOT / "src/app/api/proxy/azure/subscriptions/route.ts").read_text()
    assert "'GET', '/api/azure-subscriptions'" in source
