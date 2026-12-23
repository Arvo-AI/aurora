"""SQL Server is removed only through its own route, which checks the permission
and grants the generic connected-accounts route does not."""

from flask import Flask

from routes import account_management
from utils.auth import rbac_decorators


def test_the_generic_route_refuses_sql_server(monkeypatch):
    monkeypatch.setattr(rbac_decorators, "get_user_id_from_request", lambda: "u1")
    monkeypatch.setattr(account_management, "get_org_id_from_request", lambda: "o1")
    monkeypatch.setattr(account_management, "delete_user_secret", _touched)
    monkeypatch.setattr(account_management, "connect_to_db_as_admin", _touched)
    app = Flask(__name__)
    app.register_blueprint(account_management.account_management_bp)
    response = app.test_client().delete("/api/connected-accounts/u1/SQLServer")
    assert response.status_code == 400


def _touched(*_args):
    raise AssertionError("SQL Server credentials were touched")
