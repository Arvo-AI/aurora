"""All eleven receivers must authenticate the connection before invoking provider code."""
import ast
from contextlib import nullcontext
from unittest.mock import Mock
import hashlib
import hmac
import secrets
from pathlib import Path

import pytest
from flask import Flask
from werkzeug.exceptions import NotFound, Unauthorized

PROVIDERS = ("datadog", "grafana", "pagerduty", "opsgenie", "jira", "splunk", "newrelic",
             "dynatrace", "netdata", "spinnaker", "incidentio")
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_provider_receives_a_scoped_capability(provider):
    tree = ast.parse((ROOT / "routes" / provider / (provider + "_routes.py")).read_text())
    receivers = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and any("/webhook/<" in ast.unparse(d) for d in node.decorator_list)]
    assert len(receivers) == 1
    assert [ast.unparse(d) for d in receivers[0].decorator_list[1:]] == [f"require_alert_webhook('{provider}')"]


@pytest.mark.parametrize(("provider", "header", "prefix"), [
    ("grafana", "X-Grafana-Alerting-Signature", ""), ("jira", "X-Hub-Signature", "sha256="),
    ("pagerduty", "X-PagerDuty-Signature", "v1="),
])
def test_vendor_signature_is_mandatory(provider, header, prefix):
    from utils.web.alert_webhook import valid_delivery
    key, body = secrets.token_urlsafe(32), b"fixture notification"
    assert not valid_delivery(provider, {}, body, key)
    assert not valid_delivery(provider, {header: "fixture"}, body, key)
    signature = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    assert valid_delivery(provider, {header: prefix + signature}, body, key)


def test_connection_lifecycle_with_postgres(db_session, monkeypatch):
    from utils.web import alert_webhook as hooks
    tables = ast.parse((ROOT / "utils/db/db_utils.py").read_text())
    ddl = next(n.value for n in ast.walk(tables) if isinstance(n, ast.Constant)
               and isinstance(n.value, str) and "CREATE TABLE IF NOT EXISTS alert_webhook_bindings (" in n.value)
    with db_session.cursor() as cur:
        cur.execute("CREATE TEMP TABLE users(id TEXT PRIMARY KEY, org_id TEXT)")
        cur.execute("CREATE TEMP TABLE user_tokens(id SERIAL PRIMARY KEY, org_id TEXT, user_id TEXT, "
                    "provider TEXT, is_active BOOLEAN DEFAULT TRUE, UNIQUE(org_id,provider))")
        cur.execute(ddl.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
        cur.execute("INSERT INTO users VALUES ('fixture-user','fixture-org'),('second-user','second-org')")
        cur.execute("INSERT INTO user_tokens(org_id,user_id,provider) VALUES "
                    "('fixture-org','fixture-user','newrelic'),('second-org','second-user','newrelic')")
    db_session.commit()
    monkeypatch.setattr(hooks.db_pool, "get_admin_connection", lambda: nullcontext(db_session))
    backing = {}
    vault = Mock()
    def store(name, value):
        backing[name] = value
        return name
    vault.store_secret.side_effect = store
    vault.get_secret.side_effect = backing.__getitem__
    monkeypatch.setattr(hooks, "_store", lambda: vault)
    app = Flask(__name__)
    with app.test_request_context(headers={"X-User-ID": "fixture-user", "X-Org-ID": "fixture-org"}):
        config = hooks.provision("newrelic", "fixture-user")
        assert hooks.provision("newrelic", "fixture-user")["token"] == config["token"]
        a = hooks.provision("newrelic", "fixture-user", scope="a")["token"]
        b = hooks.provision("newrelic", "fixture-user", scope="b")["token"]
        assert a != b
        hooks.revoke_account_route("newrelic", "a")
        with pytest.raises(NotFound):
            hooks.verify_connection("newrelic", a)
        graf = hooks.provision("grafana", "fixture-user")
    with app.test_request_context(headers={"X-User-ID": "second-user", "X-Org-ID": "second-org"}):
        second = hooks.provision("newrelic", "second-user")
    with app.test_request_context():
        assert hooks.verify_connection("newrelic", config["token"]) == "fixture-user"
        assert hooks.verify_connection("newrelic", second["token"]) == "second-user"
        with pytest.raises(NotFound):
            hooks.verify_connection("netdata", config["token"])
        with pytest.raises(Unauthorized):
            hooks.verify_connection("grafana", graf["token"])
    body = b"fixture notification"
    header = hmac.new(graf["signing_key"].encode(), body, hashlib.sha256).hexdigest()
    with app.test_request_context(data=body, headers={"X-Grafana-Alerting-Signature": header}):
        assert hooks.verify_connection("grafana", graf["token"]) == "fixture-user"
        assert hooks.g.first_alert_delivery
    with db_session.cursor() as cur:
        cur.execute("DELETE FROM user_tokens WHERE org_id='fixture-org' AND provider='newrelic'")
    db_session.commit()
    with app.test_request_context():
        with pytest.raises(NotFound):
            hooks.verify_connection("newrelic", config["token"])
