from pathlib import Path
import socket



def test_stored_ci_status_checks_destination_before_connect(monkeypatch):
    from routes import connector_status

    monkeypatch.delenv("CONNECTOR_PRIVATE_HOSTS", raising=False)
    lookups = []
    def resolve(host, port, *args, **kwargs):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.27", port))]
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    attempted = []
    def refuse_socket(sock, address):
        attempted.append(True)
        raise OSError("Socket disabled by fixture")
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    result = connector_status._check_ci_provider({"base_url":"https://fixture.example",
                                                "username":"fixture", "api_token":"fixture"})
    assert not result["connected"] and "fixture.example" in lookups and not attempted


def test_stored_clients_use_the_checked_transport():
    root = Path(__file__).resolve().parents[2]
    for file, name in [("routes/connector_status.py","connector_request"),
                       ("routes/datadog/datadog_routes.py","connector_request"),
                       ("routes/pagerduty/runbook_utils.py","public_request"),
                       ("connectors/cloudbees_connector/oc_client.py","connector_http_client")]:
        source = (root / file).read_text()
        assert name in source
        assert "requests.get(" not in source and "requests.request(" not in source
