"""Fixtures for service tests that run against Aurora's real tables."""

import pytest


@pytest.fixture(scope="session")
def _schema_loaded():
    return {"done": False}


@pytest.fixture
def aurora_schema(db_session, _schema_loaded):
    """The application's own tables, created once in an empty test database.

    A cascade, a lock or a constraint is only tested against the tables as the
    server creates them. Skipped with ``db_session`` when Postgres is not reachable.
    """
    if not _schema_loaded["done"]:
        from utils.db.db_utils import initialize_tables

        initialize_tables()
        _schema_loaded["done"] = True
    return db_session
