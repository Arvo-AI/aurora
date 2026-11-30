"""Fixtures for the Slack thread-consolidation tests (no DB, no network).

sys.path and the inert POSTGRES_* env come from the root tests/conftest.py.
"""

import pytest

from utils.notifications import (
    dispatcher,
    incidentio_notification_service,
    postback_claim,
    slack_threading,
)

from .slack_fakes import FakePool, FakeSlackClient, folded_incident, standalone_incident


@pytest.fixture
def make_client():
    return FakeSlackClient


@pytest.fixture
def folded():
    return folded_incident


@pytest.fixture
def standalone():
    return standalone_incident


@pytest.fixture
def fake_pool():
    return FakePool()


@pytest.fixture
def patched_db(fake_pool, monkeypatch):
    """Route every incidents write in the notification modules to fake_pool."""
    for module in (slack_threading, dispatcher, postback_claim, incidentio_notification_service):
        monkeypatch.setattr(module, "db_pool", fake_pool.pool)
        monkeypatch.setattr(module, "set_rls_context", lambda *a, **k: "org-1")
    return fake_pool

