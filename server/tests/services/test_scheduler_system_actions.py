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


# --- the backfill runs once, not every minute -----------------------------

def _backfill_db(monkeypatch, got_lock=True, orgs=(("u1", "org-1"), ("u2", "org-2"))):
    from contextlib import contextmanager

    cur = MagicMock()
    cur.fetchone.return_value = (got_lock,)
    cur.fetchall.return_value = list(orgs)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur

    @contextmanager
    def _admin():
        yield conn

    monkeypatch.setattr(scheduler.db_pool, "get_admin_connection", _admin)
    monkeypatch.setattr(scheduler, "set_rls_context", lambda *_a, **_k: "org")
    monkeypatch.setattr("time.sleep", lambda _s: None)
    return cur


def test_backfill_seeds_each_org_missing_something(monkeypatch):
    _backfill_db(monkeypatch)
    seen = []
    monkeypatch.setattr(scheduler, "_seed_missing_system_actions",
                        lambda _cur, org, _user: seen.append(org) or 1)
    assert scheduler.backfill_missing_system_actions() == 2
    assert seen == ["org-1", "org-2"]


def test_only_one_pod_runs_the_backfill(monkeypatch):
    _backfill_db(monkeypatch, got_lock=False)
    seeded = MagicMock()
    monkeypatch.setattr(scheduler, "_seed_missing_system_actions", seeded)
    assert scheduler.backfill_missing_system_actions() == 0
    seeded.assert_not_called()


def test_one_failing_org_does_not_stop_the_others(monkeypatch):
    _backfill_db(monkeypatch)

    def _seed(_cur, org, _user):
        if org == "org-1":
            raise RuntimeError("boom")
        return 1

    monkeypatch.setattr(scheduler, "_seed_missing_system_actions", _seed)
    assert scheduler.backfill_missing_system_actions() == 1


def test_a_seed_that_fails_reports_nothing_added(monkeypatch):
    from contextlib import contextmanager

    cur = MagicMock()
    cur.fetchone.return_value = None  # no existing rows: every built-in is inserted
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.commit.side_effect = RuntimeError("commit failed")

    @contextmanager
    def _admin():
        yield conn

    monkeypatch.setattr(system_actions.db_pool, "get_admin_connection", _admin)
    assert system_actions.seed_system_actions("org-1", "u1") == 0


# --- against a real Postgres, as a role that does not bypass RLS ----------

def test_seeding_inserts_under_forced_rls_as_a_normal_role(db_session):
    """The bug the mocks hid: without the org set, a non-superuser inserts nothing.

    Runs only where Postgres is reachable (POSTGRES_HOST/PORT); everything is
    rolled back.
    """
    import uuid

    org_id, user_id = str(uuid.uuid4()), str(uuid.uuid4())
    role = "seed_test_%s" % uuid.uuid4().hex[:8]
    cur = db_session.cursor()
    cur.execute("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'actions'")
    row = cur.fetchone()
    if not row or not row[0]:
        pytest.skip("actions has no forced RLS in this database")
    cur.execute("INSERT INTO users (id, email, password_hash) VALUES (%s, %s, %s)",
                (user_id, "seed-test-%s@example.com" % user_id[:8], "x"))
    cur.execute("INSERT INTO organizations (id, name, slug, created_by) VALUES (%s, %s, %s, %s)",
                (org_id, "Seed test", "seed-test-" + org_id[:8], user_id))
    cur.execute("CREATE ROLE %s NOSUPERUSER NOBYPASSRLS" % role)
    cur.execute("GRANT SELECT, INSERT, UPDATE ON actions TO %s" % role)
    cur.execute("SET LOCAL ROLE %s" % role)

    added = system_actions.seed_system_actions_with_cursor(cur, org_id, user_id)

    cur.execute("SELECT count(*) FROM actions WHERE org_id = %s AND is_system", (org_id,))
    assert added == len(system_actions.SYSTEM_ACTIONS)
    assert cur.fetchone()[0] == added
