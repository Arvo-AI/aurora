"""What the connect page is told when a database is disconnected."""

import json

import pytest
from flask import Flask

from routes.postgres import postgres_routes


def _disconnect(monkeypatch, deleted):
    monkeypatch.setattr(postgres_routes, "delete_user_secret", lambda _user, _provider: deleted)
    monkeypatch.setattr(postgres_routes, "clear_credentials_cache", lambda _user: None)
    handler = postgres_routes.disconnect
    while hasattr(handler, "__wrapped__"):  # the permission check is covered by tests/architectural
        handler = handler.__wrapped__
    with Flask(__name__).test_request_context("/disconnect", method="POST"):
        answer = handler("user-1")
    response, status = answer if isinstance(answer, tuple) else (answer, 200)
    return status, json.loads(response.get_data(as_text=True))


def test_a_connection_that_could_not_be_removed_is_not_reported_as_disconnected(monkeypatch):
    status, said = _disconnect(monkeypatch, (False, 0))
    assert status == 500
    assert "success" not in said and "could not be removed" in said["error"]


def test_a_removed_connection_is_reported_as_disconnected(monkeypatch):
    status, said = _disconnect(monkeypatch, (True, 1))
    assert status == 200 and said["success"] is True
