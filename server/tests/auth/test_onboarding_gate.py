from unittest.mock import Mock
import pytest


@pytest.mark.parametrize(("flags", "endpoint", "method", "expected"), [
    (("org", "Team", False, False, False), "org.get_org_stats", "GET", 403),
    (("org", "Team", False, False, False), "auth.verify_email", "POST", 200),
    (("org", "Team", True, True, False), "org.get_org_stats", "GET", 403),
    (("org", "Team", True, True, False), "auth.change_password", "POST", 200),
    (("org", "Team", True, True, True), "org.get_org_stats", "GET", 200),
    ((None, None, True, False, False), "auth.setup_org", "POST", 200),
    (("org", "Default Organization", True, False, False), "org.my_invitations", "GET", 200),
    (("org", "Default Organization", True, False, False), "org.get_org_stats", "GET", 403),
    (("org", "Team", True, False, False), "org.get_org_stats", "GET", 200),
])
def test_backend_checks_account_before_serving_resources(monkeypatch, flags, endpoint, method, expected):
    import flask
    from utils.auth import internal_service as gate
    # Some suite fixtures reload Flask. Use the request proxies belonging to this app.
    for key in ("request", "g", "jsonify"):
        monkeypatch.setattr(gate, key, getattr(flask, key))
    app = flask.Flask(__name__)
    monkeypatch.setattr(gate, "lookup_user_membership", lambda _user: flags)
    app.before_request(lambda: gate.bind_request_organization(Mock()))
    app.add_url_rule("/resource", endpoint, lambda: "ok", methods=[method])
    response = app.test_client().open("/resource", method=method, headers={"X-User-ID": "actor"})
    assert response.status_code == expected

def test_a_membership_lookup_that_fails_refuses_the_request_and_the_chat(monkeypatch):
    """No answer is not a yes: the request is not served under the organization it named."""
    import flask
    from utils.auth import internal_service as gate
    for key in ("request", "g", "jsonify"):
        monkeypatch.setattr(gate, key, getattr(flask, key))
    app = flask.Flask(__name__)
    monkeypatch.setattr(gate, "lookup_user_membership", Mock(side_effect=RuntimeError("database unavailable")))
    app.before_request(lambda: gate.bind_request_organization(Mock()))
    served = []
    app.add_url_rule("/resource", "org.get_org_stats", lambda: served.append(1) or "ok")
    response = app.test_client().get("/resource", headers={"X-User-ID": "actor", "X-Org-ID": "claimed-org"})
    assert response.status_code == 503 and response.headers["Retry-After"] == "5"
    assert not served
    assert gate.account_ready("actor", "claimed-org") is False


def test_account_transitions_on_postgres(db_session):
    from utils.auth.internal_service import read_account_state, required_account_step
    with db_session.cursor() as cur:
        cur.execute("CREATE TEMP TABLE organizations (id TEXT PRIMARY KEY, name TEXT)")
        cur.execute("CREATE TEMP TABLE users (id TEXT PRIMARY KEY, org_id TEXT, email_verified BOOLEAN, "
                    "must_change_password BOOLEAN, github_user_id TEXT)")
        cur.execute("INSERT INTO organizations VALUES ('org','Fixture workspace')")
        cur.execute("INSERT INTO users VALUES ('actor',NULL,FALSE,TRUE,NULL)")
        for sql, expected in [(None, "change_password"), ("UPDATE users SET must_change_password=FALSE", "verify_email"),
                              ("UPDATE users SET email_verified=TRUE", "setup_org"),
                              ("UPDATE users SET org_id='org'", None)]:
            if sql:
                cur.execute(sql)
            assert required_account_step(read_account_state(cur, "actor")) == expected
