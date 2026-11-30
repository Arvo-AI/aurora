"""Built-in actions reach every org from the scheduler, and their first runs are spread out.

Built-ins are rows per org. They used to be seeded only when someone loaded the
action list or resolved an incident, so one added in a release could stay
missing for most orgs. The scheduler now adds whatever an org is missing.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from services.actions import scheduler
from services.actions import system_actions

ALL_KEYS = [a["system_key"] for a in system_actions.SYSTEM_ACTIONS]


def _cursor(existing_keys, admin_row=("admin-1",)):
    cur = MagicMock()
    cur.fetchall.return_value = [(k,) for k in existing_keys]
    cur.fetchone.return_value = admin_row
    return cur


@pytest.fixture
def seed(monkeypatch):
    calls = []
    monkeypatch.setattr(system_actions, "seed_system_actions",
                        lambda org, user: calls.append((org, user)) or 1)
    return calls


def test_an_org_with_every_built_in_is_left_alone(seed):
    assert scheduler._seed_missing_system_actions(_cursor(ALL_KEYS), "org-1", "u1") == 0
    assert seed == []


def test_an_org_missing_a_built_in_gets_it(seed):
    missing_one = [k for k in ALL_KEYS if k != "monitoring_coverage_scan"]
    scheduler._seed_missing_system_actions(_cursor(missing_one), "org-1", "u1")
    assert seed == [("org-1", "admin-1")]


def test_seeded_actions_are_owned_by_an_admin_when_there_is_one(seed):
    scheduler._seed_missing_system_actions(_cursor([]), "org-1", "viewer-1")
    assert seed[0][1] == "admin-1"


def test_an_org_with_no_admin_falls_back_to_the_org_representative(seed):
    scheduler._seed_missing_system_actions(_cursor([], admin_row=None), "org-1", "u1")
    assert seed == [("org-1", "u1")]


# --- first runs are spread over the interval ------------------------------

WEEK = 7 * 24 * 3600
CREATED = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def test_first_run_falls_inside_the_interval():
    first = scheduler._first_run_at("act-1", CREATED, WEEK)
    assert CREATED <= first < CREATED + timedelta(seconds=WEEK)


def test_first_run_is_stable_for_an_action():
    first = scheduler._first_run_at("act-1", CREATED, WEEK)
    again = scheduler._first_run_at("act-1", CREATED, WEEK)
    assert first == again


def test_first_runs_of_many_orgs_do_not_land_together():
    firsts = {scheduler._first_run_at("act-%d" % i, CREATED, WEEK) for i in range(200)}
    assert len(firsts) > 190


def test_a_naive_created_at_is_read_as_utc():
    naive = CREATED.replace(tzinfo=None)
    assert scheduler._first_run_at("act-1", naive, WEEK) == scheduler._first_run_at("act-1", CREATED, WEEK)
