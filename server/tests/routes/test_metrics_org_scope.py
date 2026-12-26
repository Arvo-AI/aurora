"""Every metrics query names the caller's org itself, on any database role."""
import re
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from flask import Flask

from routes import metrics_routes as mod

ORG = "org-a"
_TABLE = re.compile(r"(?:FROM|JOIN) (?:incidents|jenkins_deployment_events)\b")
_FILTER = re.compile(r"\borg_id = %s")


@pytest.mark.parametrize("view, query", [
    (mod.get_metrics_summary, ""),
    (mod.get_mttr, "severity=high&service=web"),
    (mod.get_mtts, "severity=high&service=web"),
    (mod.get_mttd, ""),
    (mod.get_incident_frequency, "group_by=service"),
    (mod.get_change_failure_rate, ""),
    (mod.get_agent_execution, ""),
])
def test_metrics_queries_are_limited_to_the_callers_org(monkeypatch, view, query):
    cursor = MagicMock()
    cursor.fetchone.return_value = (0, 0, 0, 0)
    cursor.fetchall.return_value = []

    @contextmanager
    def connection():
        yield MagicMock(cursor=lambda: cursor)

    monkeypatch.setattr(mod, "db_pool", MagicMock(get_user_connection=connection))
    monkeypatch.setattr(mod, "get_org_id_from_request", lambda: ORG)
    monkeypatch.setattr(mod, "set_rls_context", lambda *a, org_id=None, **k: org_id)
    with Flask(__name__).test_request_context(f"/?{query}"):
        response = view.__wrapped__("user")
    assert getattr(response, "status_code", 200) == 200, response

    assert cursor.execute.call_args_list
    for call in cursor.execute.call_args_list:
        sql, params = call.args
        tables = len(_TABLE.findall(sql))
        assert tables
        assert len(_FILTER.findall(sql)) == tables, sql
        # Each placeholder that filters on the org is bound to the org.
        placeholders = [m.start() for m in re.finditer("%s", sql)]
        assert len(placeholders) == len(params)
        for match in _FILTER.finditer(sql):
            assert params[placeholders.index(match.end() - 2)] == ORG, sql
