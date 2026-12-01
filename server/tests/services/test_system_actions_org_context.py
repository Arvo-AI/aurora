"""Built-in actions are seeded from background tasks too, where nothing sets the org.

`actions` is RLS-protected. Inside a request the connection pool sets the org
from the request headers; in a Celery task (the end of prediscovery, the
scheduler) it does not, and the insert was refused, so an org that never opened
the Actions page never got its Monitoring Coverage Scan.
"""

from contextlib import contextmanager

from services.actions import system_actions


class _Cursor:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.statements.append((" ".join(sql.split()), params))

    def fetchone(self):
        return None


class _Connection:
    def __init__(self):
        self.cur = _Cursor()
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True


def test_the_org_is_set_on_the_connection_before_anything_is_read_or_written(monkeypatch):
    conn = _Connection()

    @contextmanager
    def admin_connection():
        yield conn

    monkeypatch.setattr(system_actions.db_pool, "get_admin_connection", admin_connection, raising=False)

    created = system_actions.seed_system_actions("org-1", "user-1")

    first_sql, first_params = conn.cur.statements[0]
    assert first_sql == "SET myapp.current_org_id = %s"
    assert first_params == ("org-1",)
    assert any(sql.startswith("INSERT INTO actions") for sql, _ in conn.cur.statements)
    assert created == len(system_actions.SYSTEM_ACTIONS)
    assert conn.committed
