"""The audit log names Aurora for incidents no person opened."""

from datetime import datetime

import pytest

import routes.audit_routes as audit


class Cursor:
    def __init__(self, incidents):
        self._incidents, self._rows = incidents, []

    def execute(self, sql, _params=()):
        self._rows = self._incidents if "FROM incidents" in sql else []

    def fetchall(self):
        return self._rows


def _event(source, by_person=False):
    row = ("i1", source, "Disk full", "high", "open", datetime(2026, 1, 1), "u1", by_person)
    return audit._synthetic_events(Cursor([row]), "org-1", "7 days")[0]


def test_an_alert_is_aurora_and_keeps_the_account_in_the_detail():
    event = _event("grafana")
    assert event["user_id"] == "aurora"
    assert event["detail"]["account"] == "u1"


def test_an_incident_reported_in_chat_is_the_person():
    event = _event("chat", by_person=True)
    assert event["user_id"] == "u1"
    assert "account" not in event["detail"]


@pytest.mark.parametrize("source", ["chat", "monitor"])
def test_an_incident_is_whoever_started_the_run_that_opened_it(source):
    assert _event(source)["user_id"] == "aurora"
    assert _event(source, by_person=True)["user_id"] == "u1"


@pytest.mark.parametrize("event, actor", [
    ({"user_id": "u-1", "detail": {}}, "u-1"),
    ({"user_id": "aurora", "detail": {"account": "ada@example.com"}}, "Aurora"),
    ({"user_id": "", "detail": {"via": "scim", "email": "ada@example.com"}}, "SCIM"),
    ({"user_id": "u-1", "detail": {"via": "scim"}}, "u-1"),
    ({"user_id": None, "detail": None}, ""),
])
def test_the_server_names_who_acted(event, actor):
    assert audit._actor(event) == actor
