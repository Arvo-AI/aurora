"""monitor_checks against Postgres: who may take a row, save into it and close it (DEV-1880).

Every test runs in one transaction that is rolled back. Row security is tested
under a role that does not bypass it: the test database's own user may be a
superuser, which ignores row security entirely.
"""
import json
import uuid
from contextlib import contextmanager

import psycopg2
import pytest

from services.actions import monitor_checks as mc

_PROBE_ROLE = "monitor_checks_rls_probe"


class _Conn:
    """The test's connection, with commit left to the rollback at the end."""

    def __init__(self, real):
        self.real = real

    def commit(self):
        pass

    def rollback(self):
        self.real.rollback()


def _org(cur, label):
    org = str(uuid.uuid4())
    user = str(uuid.uuid4())
    cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, label + org[:8], org))
    cur.execute(
        """INSERT INTO users (id, email, password_hash, name, org_id, role)
           VALUES (%s, %s, 'x', 't', %s, 'admin')""",
        (user, "%s@example.com" % user, org),
    )
    return org, user


def _monitor(cur, org, user, instructions="Tell me if orders stop"):
    action = str(uuid.uuid4())
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    cur.execute(
        """INSERT INTO actions (id, org_id, created_by, name, instructions, trigger_type, trigger_config, mode)
           VALUES (%s, %s, %s, 'm', %s, 'on_schedule', %s, 'ask')""",
        (action, org, user, instructions, json.dumps({"interval_seconds": 3600, "monitor": True})),
    )
    return action


@pytest.fixture(autouse=True)
def _checks_on(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.delenv("MONITOR_CHECKS_ENABLED", raising=False)


@pytest.fixture
def db(db_session, monkeypatch):
    cur = db_session.cursor()
    conn = _Conn(db_session)
    state = {"org": None}

    @contextmanager
    def org_cursor(user_id, what):
        cur.execute("SET LOCAL myapp.current_org_id = %s", (state["org"],))
        yield cur, conn, state["org"]

    monkeypatch.setattr(mc, "_org_cursor", org_cursor)
    a_org, a_user = _org(cur, "checks-a-")
    b_org, b_user = _org(cur, "checks-b-")
    state["org"] = a_org
    action = _monitor(cur, a_org, a_user)

    class Db:
        pass

    d = Db()
    d.cur, d.state, d.action = cur, state, action
    d.old = mc.study_mark({"id": action, "instructions": "Tell me if orders stop"})
    d.new = mc.study_mark({"id": action, "instructions": "Tell me if orders or payments stop"})
    d.a_org, d.a_user, d.b_org, d.b_user = a_org, a_user, b_org, b_user
    return d


def _row(d):
    d.cur.execute("SET LOCAL myapp.current_org_id = %s", (d.a_org,))
    d.cur.execute(
        "SELECT org_id, study_mark, state, tries, commands, seen, strikes FROM monitor_checks WHERE action_id = %s",
        (d.action,),
    )
    row = d.cur.fetchone()
    return None if row is None else dict(zip(
        ("org_id", "study_mark", "state", "tries", "commands", "seen", "strikes"), row))


def _claim(d, mark=None):
    return mc._claim(d.cur, d.state["org"], d.action, mark or d.old)


def _new_sentence(d):
    """The person edits the monitor's sentence, as the page does."""
    d.cur.execute("UPDATE actions SET instructions = %s WHERE id = %s",
                  ("Tell me if orders or payments stop", d.action))


def _age(d, minutes):
    d.cur.execute(
        "UPDATE monitor_checks SET updated_at = NOW() - %s * INTERVAL '1 minute' WHERE action_id = %s",
        (minutes, d.action),
    )


_CHECK = {"name": "orders", "provider": "onprem_kubectl", "target": "c1", "command": "get pods",
          "window_seconds": 0, "assertion": {"expect": "number", "op": "gte", "value": 1}}


# --- taking the row for a writer -----------------------------------------------------------------

def test_a_monitor_with_no_row_is_taken_once(db):
    assert _claim(db) is True
    assert _row(db)["state"] == "writing"
    assert _row(db)["tries"] == 1
    assert _claim(db) is False


def test_a_writer_quiet_for_an_hour_is_started_once_more_and_then_never(db):
    _claim(db)
    _age(db, 59)
    assert _claim(db) is False
    _age(db, 61)
    assert _claim(db) is True
    assert _row(db)["tries"] == 2
    _age(db, 600)
    assert _claim(db) is False


@pytest.mark.parametrize("state", ["ready", "none"])
def test_a_study_that_has_its_checks_or_none_is_never_taken_again(db, state):
    _claim(db)
    db.cur.execute("UPDATE monitor_checks SET state = %s WHERE action_id = %s", (state, db.action))
    _age(db, 10_000)
    assert _claim(db) is False


def test_a_new_study_takes_the_row_and_drops_everything_from_the_old_one(db):
    _claim(db)
    assert mc.save(db.a_user, db.action, db.old, [_CHECK])
    db.cur.execute(
        "UPDATE monitor_checks SET seen = '[\"orders\"]', strikes = '{\"orders\": 1}', tries = 2 WHERE action_id = %s",
        (db.action,),
    )
    _new_sentence(db)
    assert _claim(db, db.new) is True
    row = _row(db)
    assert (row["study_mark"], row["state"], row["tries"]) == (db.new, "writing", 1)
    assert (row["commands"], row["seen"], row["strikes"]) == ([], [], {})


# --- saving and finishing ------------------------------------------------------------------------

def test_a_save_replaces_the_list_and_makes_it_ready(db):
    _claim(db)
    assert mc.save(db.a_user, db.action, db.old, [_CHECK, dict(_CHECK, name="web")])
    assert mc.save(db.a_user, db.action, db.old, [_CHECK])
    row = _row(db)
    assert row["state"] == "ready"
    assert [c["name"] for c in row["commands"]] == ["orders"]


def test_a_save_that_would_take_the_org_past_its_cap_saves_nothing(db, monkeypatch):
    other = _monitor(db.cur, db.a_org, db.a_user, "Tell me if payments stop")
    db.cur.execute("SELECT instructions FROM actions WHERE id = %s", (other,))
    other_mark = mc.study_mark({"id": other, "instructions": db.cur.fetchone()[0]})
    assert mc._claim(db.cur, db.a_org, other, other_mark)
    assert mc.save(db.a_user, other, other_mark, [_CHECK, dict(_CHECK, name="web")])
    monkeypatch.setattr(mc, "MAX_CHECKS_PER_ORG", 3)
    _claim(db)
    with pytest.raises(mc.OrgFull) as full:
        mc.save(db.a_user, db.action, db.old, [_CHECK, dict(_CHECK, name="web")])
    assert full.value.room == 1
    assert _row(db)["state"] == "writing"
    # Its own list is not counted against it.
    assert mc.save(db.a_user, db.action, db.old, [_CHECK])
    assert mc.save(db.a_user, db.action, db.old, [dict(_CHECK, name="web")])


@pytest.mark.parametrize("change, kept", [
    ("UPDATE actions SET name = 'Renamed'", True),
    ("UPDATE actions SET enabled = false", False),
    ("UPDATE actions SET trigger_config = '{\"interval_seconds\": 3600}'", False),
    # It now runs as often as its checks would.
    ("UPDATE actions SET trigger_config = '{\"monitor\": true, \"interval_seconds\": 900}'", False),
    ("UPDATE actions SET trigger_config = '{\"monitor\": true, \"interval_seconds\": 1800}'", True),
])
def test_a_paused_monitor_or_an_action_that_is_no_longer_one_loses_its_checks(db, change, kept):
    _claim(db)
    assert mc.save(db.a_user, db.action, db.old, [_CHECK])
    db.cur.execute(change + " WHERE id = %s", (db.action,))
    mc.drop_if_off(db.cur, db.action)
    assert (_row(db) is not None) is kept


def test_a_writer_whose_sentence_was_edited_meanwhile_cannot_save(db):
    # No run of the monitor has happened since the edit, so the row still carries the old mark.
    _claim(db)
    _new_sentence(db)
    assert mc.save(db.a_user, db.action, db.old, [_CHECK]) is False
    assert _row(db)["commands"] == []


def test_a_writer_whose_monitor_was_deleted_meanwhile_saves_nothing(db):
    _claim(db)
    db.cur.execute("DELETE FROM actions WHERE id = %s", (db.action,))
    assert mc.save(db.a_user, db.action, db.old, [_CHECK]) is False


def test_a_writer_for_an_old_sentence_cannot_save_into_the_new_ones_row(db):
    _claim(db)
    _new_sentence(db)
    _claim(db, db.new)
    assert mc.save(db.a_user, db.action, db.old, [_CHECK]) is False
    assert _row(db)["commands"] == []


def test_a_finished_writer_with_nothing_saved_leaves_none_and_one_that_saved_stays_ready(db):
    _claim(db)
    mc.writer_finished(db.a_user, db.action, db.old)
    assert _row(db)["state"] == "none"
    # Another step of the same study still holds the row, and may save.
    assert mc.save(db.a_user, db.action, db.old, [_CHECK])
    assert _row(db)["state"] == "ready"

    _new_sentence(db)
    _claim(db, db.new)
    assert mc.save(db.a_user, db.action, db.new, [_CHECK])
    mc.writer_finished(db.a_user, db.action, db.new)
    assert _row(db)["state"] == "ready"


def test_a_writer_that_ended_with_the_org_full_gives_the_row_back_for_when_there_is_room(db, monkeypatch):
    _claim(db)
    monkeypatch.setattr(mc, "MAX_CHECKS_PER_ORG", 0)
    mc.writer_finished(db.a_user, db.action, db.old)
    assert _row(db) is None


def test_an_old_writer_finishing_does_not_close_the_new_ones_row(db):
    _claim(db)
    _new_sentence(db)
    _claim(db, db.new)
    mc.writer_finished(db.a_user, db.action, db.old)
    assert _row(db)["state"] == "writing"


def test_the_step_is_given_for_the_monitor_as_it_is_now_and_once(db, monkeypatch):
    monkeypatch.setattr(mc, "saved_study", lambda user_id, action: "STUDY")
    prompt, meta = mc.after_monitor_run(db.a_user, db.action)
    action = {"id": db.action, "instructions": "Tell me if orders stop"}
    assert meta == {"source": "monitor_checks", "action_id": db.action, "study_mark": mc.study_mark(action)}
    assert "Tell me if orders stop\n\n----- study -----\nSTUDY\n" in prompt
    assert (_row(db)["state"], _row(db)["study_mark"]) == ("writing", mc.study_mark(action))
    # Its next run finds the row taken: a step that failed is given again only after an hour.
    assert mc.after_monitor_run(db.a_user, db.action) is None
    db.cur.execute("UPDATE monitor_checks SET updated_at = NOW() - INTERVAL '61 minutes'")
    assert mc.after_monitor_run(db.a_user, db.action) is not None
    db.cur.execute("UPDATE monitor_checks SET updated_at = NOW() - INTERVAL '61 minutes'")
    assert mc.after_monitor_run(db.a_user, db.action) is None  # twice for one study, no more


def test_deleting_the_monitor_deletes_its_checks(db):
    _claim(db)
    db.cur.execute("DELETE FROM actions WHERE id = %s", (db.action,))
    db.cur.execute("SELECT count(*) FROM monitor_checks WHERE action_id = %s", (db.action,))
    assert db.cur.fetchone()[0] == 0


# --- one org never reaches another's -------------------------------------------------------------

@pytest.fixture
def as_app_role(db):
    """Run the rest of the test as a role that row security applies to."""
    db.cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (_PROBE_ROLE,))
    if not db.cur.fetchone():
        db.cur.execute("CREATE ROLE %s NOLOGIN NOSUPERUSER NOBYPASSRLS" % _PROBE_ROLE)
    db.cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON monitor_checks TO %s" % _PROBE_ROLE)
    # UPDATE, as the app's own role has: a save locks the action's row (FOR SHARE).
    db.cur.execute("GRANT SELECT, UPDATE ON actions, auto_monitors TO %s" % _PROBE_ROLE)
    _claim(db)
    mc.save(db.a_user, db.action, db.old, [_CHECK])
    db.cur.execute("SET LOCAL ROLE %s" % _PROBE_ROLE)
    db.state["org"] = db.b_org
    return db


def test_another_org_does_not_see_the_row(as_app_role):
    d = as_app_role
    d.cur.execute("SET LOCAL myapp.current_org_id = %s", (d.b_org,))
    d.cur.execute("SELECT count(*) FROM monitor_checks WHERE action_id = %s", (d.action,))
    assert d.cur.fetchone()[0] == 0


def test_another_org_cannot_save_into_or_close_the_row(as_app_role):
    d = as_app_role
    assert mc.save(d.b_user, d.action, d.old, [dict(_CHECK, name="planted")]) is False
    mc.writer_finished(d.b_user, d.action, d.old)
    d.cur.execute("RESET ROLE")
    row = _row(d)
    assert row["state"] == "ready"
    assert [c["name"] for c in row["commands"]] == ["orders"]


def test_another_org_cannot_take_the_row_over(as_app_role):
    d = as_app_role
    d.cur.execute("SAVEPOINT takeover")
    try:
        taken = mc._claim(d.cur, d.b_org, d.action, "bbbb2222")
    except psycopg2.Error:
        # Row security refuses the conflicting row outright.
        d.cur.execute("ROLLBACK TO SAVEPOINT takeover")
        taken = False
    assert taken is False
    d.cur.execute("RESET ROLE")
    row = _row(d)
    assert (row["org_id"], row["study_mark"], row["state"]) == (d.a_org, d.old, "ready")


def test_a_run_naming_another_orgs_monitor_starts_and_saves_nothing_even_without_rls(db, monkeypatch):
    # The test's database user bypasses RLS: this is the org_id in each query on its own.
    _claim(db)
    monkeypatch.setattr(mc, "saved_study", lambda user_id, action: "STUDY")
    db.state["org"] = db.b_org
    assert mc.after_monitor_run(db.b_user, db.action) is None
    assert mc.save(db.b_user, db.action, db.old, [{"name": "x"}]) is False
    mc.writer_finished(db.b_user, db.action, db.old)
    db.state["org"] = db.a_org
    row = _row(db)
    assert (row["state"], row["commands"]) == ("writing", [])
