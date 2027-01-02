"""Automatic monitors against Postgres: what a run may make, what it counts, what Slack is asked, and the reset.

Every test runs in one transaction that is rolled back.
"""
import json
import sys
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from services.actions import auto_monitors as am
from services.actions import auto_monitors_reset as reset


def _org(cur, label):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, label + org[:8], org))
    cur.execute("INSERT INTO users (id, email, password_hash, name, org_id, role) VALUES (%s, %s, 'x', 't', %s, 'admin')",
                (user, "%s@example.com" % user, org))
    return org, user


def _monitor(cur, org, user, name):
    cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    cur.execute(
        "INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, trigger_config, mode) "
        "VALUES (%s, %s, %s, 'It must work.', 'on_schedule', %s, 'ask') RETURNING id::text",
        (org, user, name, json.dumps({"interval_seconds": 86400, "monitor": True})))
    return cur.fetchone()[0]


class _Slack:
    def __init__(self):
        self.sent, self.fail = [], False

    def send_message(self, channel, text, blocks=None, **_):
        if self.fail:
            raise RuntimeError("slack is down")
        self.sent.append(SimpleNamespace(channel=channel, text=text, blocks=blocks))


@pytest.fixture
def db(db_session, aurora_schema, monkeypatch):
    from connectors.slack_connector import client as slack_client
    from services.actions import monitor_incidents
    from utils.auth import stateless_auth
    from utils.db import connection_pool
    from utils.notifications import slack_notification_service

    cur = db_session.cursor()

    class Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            cur.execute("RELEASE SAVEPOINT one; SAVEPOINT one")

        def rollback(self):
            cur.execute("ROLLBACK TO SAVEPOINT one")

    class _Cursor:
        def __enter__(self):
            return cur

        def __exit__(self, *exc):
            return False

    @contextmanager
    def connection():
        cur.execute("SAVEPOINT one")
        yield Conn()

    def set_context(cursor, conn, user_id, log_prefix=""):
        cursor.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
        if row:
            cursor.execute("SET LOCAL myapp.current_org_id = %s", (row[0],))
        return row[0] if row else None

    d = SimpleNamespace(cur=cur, slack=_Slack(), posts_on=True, channel="C-INC", closed=[], audit=[])
    monkeypatch.setattr(connection_pool.db_pool, "get_admin_connection", connection)
    monkeypatch.setattr(stateless_auth, "set_rls_context", set_context)
    monkeypatch.setattr(stateless_auth, "get_org_preference", lambda org, key, default=None, strict=False: d.posts_on)
    monkeypatch.setattr(slack_client, "get_slack_client_for_user", lambda user: d.slack)
    monkeypatch.setattr(slack_notification_service, "_get_incidents_channel_id", lambda user, client: d.channel)
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda cur, org, user, action, system=None: d.closed.append(action))
    monkeypatch.setitem(sys.modules, "routes.audit_routes", SimpleNamespace(record_audit_event=lambda *a: d.audit.append(a)))
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    d.org, d.user = _org(cur, "auto-a-")
    d.other_org, d.other_user = _org(cur, "auto-b-")
    cur.execute("SET LOCAL myapp.current_org_id = %s", (d.org,))
    return d


def _make(d, service, session="run-1", account="aws 111", why="Nothing watched it."):
    """What manage_alert(op='create') does in the run: the monitor, then its row."""
    refused = am.refusal(d.cur, d.org, session, service)
    if refused:
        return refused
    am.record(d.cur, d.org, session, service, account, why, _monitor(d.cur, d.org, d.user, service))
    return None


def _row(d, service):
    d.cur.execute("SELECT missed, asked_at IS NOT NULL, answer, action_id::text FROM auto_monitors "
                  "WHERE org_id = %s AND kind = 'monitor' AND service = %s", (d.org, service))
    return d.cur.fetchone()


def _a_day_later(d):
    d.cur.execute("UPDATE auto_monitors SET missed_at = missed_at - INTERVAL '1 day' WHERE org_id = %s", (d.org,))


def _gone_twice(d, service="checkout"):
    am.report(d.cur, d.org, "run-2", [], [service], [])
    _a_day_later(d)
    am.report(d.cur, d.org, "run-3", [], [service], [])


# --- making ---------------------------------------------------------------------------------------

def test_a_second_run_makes_no_monitor_twice_and_a_deleted_one_does_not_come_back(db):
    assert _make(db, "checkout") is None
    assert "made a monitor on this before" in _make(db, "Checkout", session="run-2")
    db.cur.execute("DELETE FROM actions WHERE org_id = %s AND name = 'checkout'", (db.org,))
    assert "made a monitor on this before" in _make(db, "checkout", session="run-3")
    accounts, deleted = am.known(db.cur, db.org)
    assert (accounts, deleted) == ({}, [{"asset": "checkout", "account": "aws 111"}])


def test_one_run_makes_ten_at_most_and_the_next_run_goes_on(db):
    for n in range(am.MAX_NEW_PER_RUN):
        assert _make(db, "svc-%d" % n) is None
    assert "has made its 10 monitors" in _make(db, "one-more")
    assert _make(db, "one-more", session="run-2") is None


def test_the_run_is_told_which_monitors_it_made_and_where(db):
    _make(db, "checkout", account="aws 111")
    by_a_person = _monitor(db.cur, db.org, db.user, "billing")
    accounts, deleted = am.known(db.cur, db.org)
    assert list(accounts.values()) == [{"account": "aws 111", "why": "Nothing watched it.", "system": ""}]
    assert by_a_person not in accounts
    assert deleted == []


def test_another_organization_s_rows_do_not_count(db):
    _make(db, "checkout")
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.other_org,))
    assert am.refusal(db.cur, db.other_org, "run-1", "checkout") is None
    assert am.known(db.cur, db.other_org) == ({}, [])


# --- a service that is gone -------------------------------------------------------------------------

def test_gone_twice_a_day_apart_is_asked_once(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    am.after_run(db.user, "run-2")
    assert _row(db, "checkout")[:2] == (1, False)
    assert db.slack.sent == []

    _a_day_later(db)
    am.report(db.cur, db.org, "run-3", [], ["Checkout"], [])
    am.after_run(db.user, "run-3")
    assert _row(db, "checkout")[:2] == (2, True)
    (post,) = db.slack.sent
    assert post.text.splitlines() == [
        "*checkout* in aws 111 seems to be gone: Aurora looked for it twice, 20 hours or more apart, and did not find it.",
        "Its monitor watches: It must work.",
        ("Delete the monitor? Delete also closes the incident it has open, unless another alert is attached to that one. "
         "Keep leaves it running, and Aurora will not ask again.")]
    assert post.channel == "C-INC"
    assert [b["action_id"] for b in post.blocks[1]["elements"]] == [am.ACTION_DELETE, am.ACTION_KEEP]

    _a_day_later(db)
    am.report(db.cur, db.org, "run-4", [], ["checkout"], [])
    am.after_run(db.user, "run-4")
    assert len(db.slack.sent) == 1


def test_two_runs_on_one_day_are_one_miss(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    am.report(db.cur, db.org, "run-3", [], ["checkout"], [])
    assert _row(db, "checkout")[0] == 1


def test_a_service_seen_again_starts_over(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    _a_day_later(db)
    # A run that read nothing, or did not look, says nothing about it.
    am.report(db.cur, db.org, "run-3", [], [], [])
    assert _row(db, "checkout")[0] == 1
    am.report(db.cur, db.org, "run-3", [], [], [], ("Checkout",))
    assert _row(db, "checkout")[0] == 0


def test_a_monitor_a_person_renamed_is_known_by_its_new_name(db):
    _make(db, "checkout")
    db.cur.execute("UPDATE actions SET name = 'Checkout API' WHERE org_id = %s AND name = 'checkout'", (db.org,))
    assert am.report(db.cur, db.org, "run-2", [], ["checkout api"], [])["gone_counted"] == 1
    am.report(db.cur, db.org, "run-3", [], [], [], ("Checkout API",))
    assert _row(db, "checkout")[0] == 0


def test_lost_access_is_not_a_service_that_is_gone(db):
    _make(db, "checkout", account="aws 111")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    _a_day_later(db)
    am.report(db.cur, db.org, "run-3", [], ["checkout"], ["AWS 111: access denied"])
    am.after_run(db.user, "run-3")
    assert _row(db, "checkout")[:2] == (1, False)
    # No question about the service: the channel hears that the account could not be read.
    assert [(m.blocks, "could not read *AWS 111: access denied*" in m.text) for m in db.slack.sent] == [(None, True)]
    # Either may be the longer spelling, and a full stop after it is not part of it.
    am.report(db.cur, db.org, "run-3", [], ["checkout"], ["111."])
    assert _row(db, "checkout")[0] == 1
    # The id counts as a whole word: another account that only contains it is another account.
    _a_day_later(db)
    am.report(db.cur, db.org, "run-4", [], ["checkout"], ["aws 1112", "cluster-aws 111x"])
    assert _row(db, "checkout")[0] == 2


@pytest.mark.parametrize("apart", ["4 days", "7 days", "30 days"])
def test_discovery_that_runs_weekly_or_was_paused_still_asks_at_the_second_miss(db, apart):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    db.cur.execute("UPDATE auto_monitors SET missed_at = missed_at - %s::interval WHERE org_id = %s", (apart, db.org))
    am.report(db.cur, db.org, "run-3", [], ["checkout"], [])
    am.after_run(db.user, "run-3")
    assert _row(db, "checkout")[:2] == (2, True)
    assert len(db.slack.sent) == 1


def test_a_question_left_unanswered_for_a_week_still_takes_its_delete(db):
    row_id, action = _asked(db)
    db.cur.execute("UPDATE auto_monitors SET missed_at = missed_at - INTERVAL '7 days' WHERE org_id = %s", (db.org,))
    am.report(db.cur, db.org, "run-4", [], ["checkout"], [])
    assert am.decide(db.user, row_id, True, True) == ("deleted", "checkout")


def test_a_question_is_not_posted_when_the_service_was_found_again_before_it_went_out(db):
    _make(db, "checkout")
    _gone_twice(db)
    row_id = am._read_run(db.user, "run-3")[2][0][0]
    # Another run ended between this run's read and its post.
    am.report(db.cur, db.org, "run-4", [], [], [], ("checkout",))
    am._ask(db.user, db.slack, "C-INC", row_id, "checkout")
    assert db.slack.sent == []
    assert _row(db, "checkout")[:2] == (0, False)
    # Gone again later, it is asked about then.
    _gone_twice(db)
    am.after_run(db.user, "run-6")
    assert len(db.slack.sent) == 1


def test_a_delete_that_cannot_close_the_incident_deletes_nothing_and_the_question_stands(db, monkeypatch):
    from services.actions import monitor_incidents

    row_id, action = _asked(db)
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda cur, org, user, act, system=None: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        am.decide(db.user, row_id, True, True)
    assert _row(db, "checkout")[2:] == (None, action)
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()
    assert db.audit == []


def test_a_delete_that_fails_after_closing_the_incident_leaves_the_incident_open(db, monkeypatch):
    from services.actions import monitor_incidents

    row_id, action = _asked(db)
    incident, _chat = _incident(db, action)
    db.cur.execute("UPDATE incidents SET status = 'investigating' WHERE id = %s", (incident,))
    db.cur.execute("RELEASE SAVEPOINT one; SAVEPOINT one")
    told = []

    def close_then_break(cur, org, user, act, system=None):
        assert monitor_incidents._close_in(cur, org, user, act, "") == incident
        raise RuntimeError("the delete failed")

    monkeypatch.setattr(monitor_incidents, "close_for_deleted", close_then_break)
    monkeypatch.setattr(monitor_incidents, "announce_closed", lambda *a: told.append(a))
    with pytest.raises(RuntimeError):
        am.decide(db.user, row_id, True, True)
    db.cur.execute("SELECT status FROM incidents WHERE id = %s", (incident,))
    assert db.cur.fetchone()[0] == "investigating"
    assert told == []


def test_a_delete_closes_the_incident_in_the_same_step_and_says_so_once_it_is_saved(db, monkeypatch):
    from services.actions import monitor_incidents

    row_id, action = _asked(db)
    incident, _chat = _incident(db, action)
    db.cur.execute("UPDATE incidents SET status = 'investigating' WHERE id = %s", (incident,))
    told = []
    monkeypatch.setattr(monitor_incidents, "close_for_deleted",
                        lambda cur, org, user, act, system=None: monitor_incidents._close_in(cur, org, user, act, ""))
    monkeypatch.setattr(monitor_incidents, "announce_closed", lambda *a: told.append(a))
    assert am.decide(db.user, row_id, True, True) == ("deleted", "checkout")
    db.cur.execute("SELECT status FROM incidents WHERE id = %s", (incident,))
    assert db.cur.fetchone()[0] == "resolved"
    assert told == [(db.user, db.org, incident)]
    # With no incident open there is nothing to say.
    del told[:]
    _make(db, "search")
    _gone_twice(db, "search")
    am.after_run(db.user, "run-3")
    row, asking = _button(db)
    assert am.decide(db.user, row, True, True, asking) == ("deleted", "search")
    assert told == []
    assert told == []


def test_an_answer_to_a_row_that_went_away_meanwhile_changes_nothing(db):
    _row_id, action = _asked(db)
    assert am._apply(db.user, db.org, str(uuid.uuid4()), "checkout", action, True) == "already"
    assert am._apply(db.user, db.org, str(uuid.uuid4()), "checkout", action, False) == "already"
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()


def test_the_asker_is_answered_when_the_run_cannot_be_read(db, monkeypatch):
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append(text))
    monkeypatch.setattr(am, "_read_run", lambda user, session: None)
    am.after_run(db.user, "run-1", {"user_id": db.user})
    am.after_run(db.user, "run-1")
    assert said == ["I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry."]


def test_a_question_that_could_not_be_posted_is_asked_by_the_next_run(db):
    _make(db, "checkout")
    _gone_twice(db)
    db.slack.fail = True
    am.after_run(db.user, "run-3")
    assert _row(db, "checkout")[1] is False
    db.slack.fail = False
    am.after_run(db.user, "run-4")
    assert _row(db, "checkout")[1] is True
    assert len(db.slack.sent) == 1


# --- the post after a run ---------------------------------------------------------------------------

def test_what_a_run_made_is_not_posted_and_an_account_it_could_not_read_is(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-1", [{"service": "old-batch", "why": "no runs since May"}], [], [])
    am.after_run(db.user, "run-1")
    assert db.slack.sent == []
    _make(db, "search", session="run-2")
    am.report(db.cur, db.org, "run-2", [], [], ["cluster-9"])
    am.after_run(db.user, "run-2")
    (post,) = db.slack.sent
    assert "could not read *cluster-9*" in post.text
    assert "search" not in post.text


def test_the_counts_of_a_run_reach_the_one_who_asked(db, monkeypatch):
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append(text))
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(db.user, "run-1")
    am.report(db.cur, db.org, "run-1", [], [], [], counts={"found": 4, "covered": 4})
    am.ended_ok(db.user, "run-1")
    am.after_run(db.user, "run-1", {"user_id": db.user})
    assert said == ["I found 4 systems. 4 of them already had a working alert. Nothing needs a new monitor."]
    assert am.last_run(db.cur, db.org)["result"] == said[0]


def test_a_name_the_model_wrote_with_a_nul_in_it_is_still_stored(db):
    assert _make(db, "checkout", account="aws\x00 111", why="Takes\x00 payments.") is None
    done = am.report(db.cur, db.org, "run-1", [{"service": "old\x00-batch", "why": "no\x00 runs"}], ["gone\x00-svc"], ["acct\x00-9"])
    assert done == {"status": "saved", "idle": 1, "gone_counted": 0}
    db.cur.execute("SELECT kind, service, account, why FROM auto_monitors WHERE org_id = %s ORDER BY kind", (db.org,))
    assert db.cur.fetchall() == [("idle", "old-batch", "", "no runs"), ("monitor", "checkout", "aws 111", "Takes payments."),
                                 ("unreadable", "acct-9", "", "")]


def test_the_person_who_asked_is_answered_even_when_slack_hears_nothing(db, monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append((reply["session_id"], text)))
    db.channel = None
    reply = {"user_id": db.user, "session_id": "chat-1", "source": ""}
    am.after_run(db.user, "run-0", reply)
    _make(db, "checkout")
    am.after_run(db.user, "run-1", reply, False)
    assert said == [
        ("chat-1", "I looked at what is connected and found nothing that needs a new monitor."),
        ("chat-1", "I set up a monitor: checkout. I now study it and add a monitor for each of its parts. They show on "
                   "the Monitoring page as the study ends: that can take about half an hour. I could not finish, so there "
                   "may be more: ask me again to go on.")]
    assert db.slack.sent == []


def test_a_long_why_is_cut_at_a_word(db):
    _make(db, "checkout", why="word " * 100)
    db.cur.execute("SELECT why FROM auto_monitors WHERE service = 'checkout'")
    why = db.cur.fetchone()[0]
    assert len(why) <= 300
    assert why.endswith("word\u2026")


def test_nothing_new_posts_nothing(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [{"service": "old-batch", "why": ""}], [], [])
    am.after_run(db.user, "run-2")
    assert db.slack.sent == []


@pytest.mark.parametrize("posts_on, channel", [(False, "C-INC"), (True, None)])
def test_with_the_setting_off_or_no_channel_nothing_is_posted_or_asked(db, posts_on, channel):
    db.posts_on, db.channel = posts_on, channel
    _make(db, "checkout")
    _gone_twice(db)
    am.after_run(db.user, "run-1")
    assert db.slack.sent == []
    assert _row(db, "checkout")[1] is False


# --- the answer -------------------------------------------------------------------------------------

def _button(db, post=-1):
    """The row and the asking that the buttons of a posted question carry."""
    row_id, _, asked = db.slack.sent[post].blocks[1]["elements"][0]["value"].partition(":")
    return row_id, asked


def _asked(db):
    _make(db, "checkout")
    _gone_twice(db)
    am.after_run(db.user, "run-3")
    return _button(db)[0], _row(db, "checkout")[3]


def test_delete_closes_the_incident_removes_the_monitor_and_the_service_can_be_watched_again(db):
    row_id, action = _asked(db)
    assert am.decide(db.user, row_id, True, True) == ("deleted", "checkout")
    assert db.closed == [action]
    assert db.audit[0][2] == "alert_delete"
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone() is None
    db.cur.execute("SELECT kind, answer, action_id::text FROM auto_monitors WHERE id = %s", (row_id,))
    assert db.cur.fetchone() == ("gone", "delete", action)
    assert am.decide(db.user, row_id, True, True) == ("missing", None)
    # It was deleted because it was gone, not because nobody wanted it: back again, it is watched again.
    assert _make(db, "checkout", session="run-9") is None
    assert am.known(db.cur, db.org)[1] == []


def test_a_delete_pressed_after_the_service_came_back_deletes_nothing(db):
    row_id, action = _asked(db)
    am.report(db.cur, db.org, "run-4", [], [], [], ("checkout",))
    assert am.decide(db.user, row_id, True, True) == ("back", "checkout")
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()
    assert db.closed == []
    # Gone again for two days, it is asked about again.
    _gone_twice(db)
    am.after_run(db.user, "run-6")
    assert len(db.slack.sent) == 2


def test_a_keep_pressed_after_the_service_came_back_is_not_kept_for_good(db):
    row_id, _action = _asked(db)
    am.report(db.cur, db.org, "run-4", [], [], [], ("checkout",))
    assert am.decide(db.user, row_id, False, True) == ("back", "checkout")
    assert _row(db, "checkout")[2] is None
    # So when it really goes, the question comes.
    _gone_twice(db)
    am.after_run(db.user, "run-6")
    assert len(db.slack.sent) == 2


def test_a_keep_counts_only_if_the_service_is_still_gone_when_it_is_claimed(db, monkeypatch):
    row_id, _action = _asked(db)
    found_again = am._apply
    monkeypatch.setattr(am, "_apply", lambda *a: am.report(db.cur, db.org, "run-9", [], [], [], ("checkout",)) and found_again(*a))
    assert am.decide(db.user, row_id, False, True) == ("back", "checkout")
    assert _row(db, "checkout")[2] is None


def test_a_question_about_a_monitor_deleted_on_the_page_says_so(db):
    row_id, action = _asked(db)
    db.cur.execute("DELETE FROM actions WHERE id = %s", (action,))
    assert am.decide(db.user, row_id, True, True) == ("missing", "checkout")


def test_keep_leaves_the_monitor_and_is_not_asked_again(db):
    row_id, action = _asked(db)
    assert am.decide(db.user, row_id, False, True) == ("kept", "checkout")
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()
    assert db.closed == []
    _gone_twice(db)
    am.after_run(db.user, "run-5")
    assert len(db.slack.sent) == 1


def test_an_answer_needs_the_role_and_a_service_that_was_never_missed_is_not_deleted(db):
    row_id, action = _asked(db)
    assert am.decide(db.user, row_id, True, False) == ("not_allowed", "checkout")
    # Keep too: it would end the question for the people who may delete.
    assert am.decide(db.user, row_id, False, False) == ("not_allowed", "checkout")
    assert _row(db, "checkout")[2] is None
    assert am.decide(db.other_user, row_id, True, True) == ("missing", None)
    _make(db, "billing")
    db.cur.execute("SELECT id::text FROM auto_monitors WHERE service = 'billing'")
    assert am.decide(db.user, db.cur.fetchone()[0], True, True) == ("back", "billing")
    db.cur.execute("SELECT COUNT(*) FROM actions WHERE org_id = %s", (db.org,))
    assert db.cur.fetchone()[0] == 2


# --- the reset --------------------------------------------------------------------------------------

def _incident(d, action, alert_from_elsewhere=False):
    d.cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, started_at) VALUES (%s, %s, 'monitor', %s, NOW()) "
                  "RETURNING id::text", (d.user, d.org, uuid.uuid4().int % 10**9))
    incident = d.cur.fetchone()[0]
    chat = "chat-" + uuid.uuid4().hex[:12]
    d.cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title) VALUES (%s, %s, %s, 'run')", (chat, d.user, d.org))
    d.cur.execute("INSERT INTO action_runs (action_id, org_id, user_id, chat_session_id, incident_id, trigger_context) "
                  "VALUES (%s, %s, %s, %s, %s, %s)",
                  (action, d.org, d.user, chat, incident, json.dumps({"opened_incident": True})))
    if alert_from_elsewhere:
        d.cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id) "
                      "VALUES (%s, %s, %s, 'datadog', 7)", (d.user, d.org, incident))
    return incident, chat


def _count(d, table, ids):
    d.cur.execute("SELECT COUNT(*) FROM %s WHERE id::text = ANY(%%s)" % table, (list(ids),))
    return d.cur.fetchone()[0]


def test_the_reset_removes_what_the_feature_made_and_nothing_a_person_made(db):
    _make(db, "checkout")
    _make(db, "search")
    am.report(db.cur, db.org, "run-1", [{"service": "old-batch", "why": ""}], [], [])
    made = _row(db, "checkout")[3]
    shared = _row(db, "search")[3]
    own_incident, run_chat = _incident(db, made)
    kept_incident, _ = _incident(db, shared, alert_from_elsewhere=True)
    db.cur.execute("INSERT INTO artifacts (org_id, user_id, title, content, category) VALUES "
                   "(%s, %s, %s, 's', 'artifact'), (%s, %s, 'Runbook', 'r', 'artifact') RETURNING id::text",
                   (db.org, db.user, "Monitor study: %s abcd1234" % made, db.org, db.user))
    study, runbook = (r[0] for r in db.cur.fetchall())
    persons = _monitor(db.cur, db.org, db.user, "billing")
    persons_incident, persons_chat = _incident(db, persons)

    found = reset.find(db.cur, SimpleNamespace(commit=lambda: None))
    (org,) = [o for o in found if o["org_id"] == db.org]
    assert sorted(org["monitors"]) == sorted([made, shared])
    assert org["incidents"] == [own_incident]
    assert org["rows"] == 3
    reset.delete(db.cur, SimpleNamespace(commit=lambda: None), org)

    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.org,))
    assert _count(db, "actions", [made, shared]) == 0
    assert _count(db, "actions", [persons]) == 1
    assert _count(db, "incidents", [own_incident]) == 0
    assert _count(db, "incidents", [kept_incident, persons_incident]) == 2
    assert _count(db, "chat_sessions", [run_chat]) == 0
    assert _count(db, "chat_sessions", [persons_chat]) == 1
    assert _count(db, "artifacts", [study]) == 0
    assert _count(db, "artifacts", [runbook]) == 1
    db.cur.execute("SELECT COUNT(*) FROM auto_monitors WHERE org_id = %s", (db.org,))
    assert db.cur.fetchone()[0] == 0


def test_the_reset_refuses_while_the_switch_is_on(db, monkeypatch, capsys):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert reset.main() == 1
    assert "Turn it off" in capsys.readouterr().out


def test_the_reset_deletes_nothing_without_a_yes(db, monkeypatch):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    _make(db, "checkout")
    assert reset.main() == 1
    assert _row(db, "checkout") is not None


def test_a_chat_asked_about_the_run_hears_how_it_stands(db, monkeypatch):
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    assert am.last_run(db.cur, db.org) is None
    db.cur.execute(
        "INSERT INTO chat_sessions (id, user_id, org_id, title, messages, ui_state, status) VALUES "
        "('run-1', %s, %s, 'Set up monitors', '[]', %s, 'in_progress')",
        (db.user, db.org, '{"triggerMetadata": {"source": "auto_monitors"}}'))
    # A chat that says it is a run, as its owner can make any chat of theirs say, is not one.
    db.cur.execute("UPDATE chat_sessions SET started_by_aurora = TRUE WHERE id = 'run-1'")
    assert am.last_run(db.cur, db.org) is None
    am.began(db.user, "run-1")
    am.began(db.user, "run-1")
    # Without Redis the chat's own word is all there is; with it, the hold on the org decides.
    monkeypatch.setattr(am, "_is_held", lambda org: None)
    assert am.last_run(db.cur, db.org) == {"state": "running"}
    monkeypatch.setattr(am, "_is_held", lambda org: True)
    assert am.last_run(db.cur, db.org) == {"state": "running"}
    # Its worker died: the chat still says in progress, and nothing holds the org any more.
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    assert am.last_run(db.cur, db.org)["result"] == (
        "I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry.")
    _make(db, "checkout")
    # Its chat ended without an error, as it does when the model call failed: without its report the run did not finish.
    db.cur.execute("UPDATE chat_sessions SET status = 'completed' WHERE id = 'run-1'")
    assert am.ended_ok(db.user, "run-1") is False
    assert am.last_run(db.cur, db.org)["result"].endswith("I could not finish, so there may be more: ask me again to go on.")
    am.report(db.cur, db.org, "run-1", [], [], [])
    assert am.ended_ok(db.user, "run-1") is True
    ended = am.last_run(db.cur, db.org)
    assert (ended["state"], ended["result"]) == ("finished", "I set up a monitor: checkout. It is on the Monitoring page.")
    db.cur.execute(
        "INSERT INTO chat_sessions (id, user_id, org_id, title, messages, ui_state, status, created_at) VALUES "
        "('forged', %s, %s, 'mine', '[]', %s, 'failed', NOW() + INTERVAL '1 minute')",
        (db.user, db.org, '{"triggerMetadata": {"source": "auto_monitors"}}'))
    db.cur.execute("UPDATE chat_sessions SET started_by_aurora = TRUE WHERE id = 'forged'")
    assert am.last_run(db.cur, db.org)["result"] == ended["result"]
    # The next run is queued: that is the one a chat is told about, not the last one's result.
    monkeypatch.setattr(am, "_is_held", lambda org: True)
    assert am.last_run(db.cur, db.org) == {"state": "running"}
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    (org,) = [o for o in reset.find(db.cur, SimpleNamespace(commit=lambda: None)) if o["org_id"] == db.org]
    assert "forged" not in org["chats"]
    assert "run-1" in org["chats"]
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.other_org,))
    assert am.last_run(db.cur, db.other_org) is None


def test_the_reset_deletes_after_a_yes_and_then_finds_nothing(db, monkeypatch, capsys):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    monkeypatch.setattr("builtins.input", lambda prompt: " Yes ")
    _make(db, "checkout")
    persons = _monitor(db.cur, db.org, db.user, "billing")
    assert reset.main() == 0
    said = capsys.readouterr().out
    assert "monitors: checkout" in said
    assert "billing" not in said
    assert "Deleted." in said
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.org,))
    db.cur.execute("SELECT id::text FROM actions WHERE org_id = %s", (db.org,))
    assert db.cur.fetchall() == [(persons,)]
    assert reset.main() == 0
    assert "Nothing to delete" in capsys.readouterr().out


# --- what the page and the chat are told ------------------------------------------------------------

def test_the_page_marks_only_the_monitors_aurora_made_with_why(db):
    from routes.actions import actions_routes

    _make(db, "checkout", why="Nothing watched the checkout API.")
    made = _row(db, "checkout")[3]
    persons = _monitor(db.cur, db.org, db.user, "billing")
    am.report(db.cur, db.org, "run-1", [{"service": "old-batch", "why": "no traffic"}], [], [])
    rows = [{"id": made}, {"id": persons}]
    actions_routes._attach_made_by_aurora(db.cur, rows)
    assert rows == [{"id": made, "made_by_aurora": True, "made_why": "Nothing watched the checkout API.",
                     "part_of": None, "parts": 0}, {"id": persons}]
    # Another organization's page learns nothing of these: as a role that row security applies to.
    db.cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'auto_monitors_rls_probe'")
    if not db.cur.fetchone():
        db.cur.execute("CREATE ROLE auto_monitors_rls_probe NOLOGIN NOSUPERUSER NOBYPASSRLS")
    db.cur.execute("GRANT SELECT ON auto_monitors TO auto_monitors_rls_probe")
    db.cur.execute("SET LOCAL ROLE auto_monitors_rls_probe")
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.other_org,))
    rows = [{"id": made}]
    actions_routes._attach_made_by_aurora(db.cur, rows)
    assert rows == [{"id": made}]
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.org,))
    actions_routes._attach_made_by_aurora(db.cur, rows)
    assert rows[0]["made_by_aurora"] is True
    db.cur.execute("RESET ROLE")


def test_a_person_is_named_by_name_then_by_email_and_a_stranger_is_not_named(db):
    assert am.person_name(db.user) == "t"
    db.cur.execute("UPDATE users SET name = '' WHERE id = %s", (db.user,))
    assert am.person_name(db.user) == "%s@example.com" % db.user
    assert am.person_name(str(uuid.uuid4())) == ""
    assert am.person_name("not an id that exists") == ""


def test_each_report_replaces_what_the_last_one_left_alone(db):
    am.report(db.cur, db.org, "run-1", [{"service": "old-batch", "why": "w"}, "OLD-BATCH"], [], ["acct-9"])
    am.report(db.cur, db.org, "run-2", ["quiet-queue"], [], [])
    db.cur.execute("SELECT kind, service, session_id FROM auto_monitors WHERE org_id = %s", (db.org,))
    assert db.cur.fetchall() == [("idle", "quiet-queue", "run-2")]


def test_an_answer_counts_once_and_a_service_deleted_twice_keeps_one_record(db):
    row_id, _ = _asked(db)
    assert am.decide(db.user, row_id, True, True) == ("deleted", "checkout")
    assert am.decide(db.user, row_id, False, True) == ("missing", None)
    # It came back, was watched again, went away again and was deleted again.
    assert _make(db, "checkout", session="run-7") is None
    db.cur.execute("SELECT id::text FROM auto_monitors WHERE org_id = %s AND kind = 'monitor' AND service = 'checkout'", (db.org,))
    again = db.cur.fetchone()[0]
    db.cur.execute("UPDATE auto_monitors SET missed = 2 WHERE id = %s", (again,))
    assert am.decide(db.user, again, False, True) == ("kept", "checkout")
    assert am.decide(db.user, again, True, True) == ("already", "checkout")
    db.cur.execute("UPDATE auto_monitors SET answer = NULL, missed = 2 WHERE id = %s", (again,))
    assert am.decide(db.user, again, True, True) == ("deleted", "checkout")
    db.cur.execute("SELECT kind, answer FROM auto_monitors WHERE org_id = %s AND service = 'checkout'", (db.org,))
    assert db.cur.fetchall() == [("gone", "delete")]


def test_a_delete_counts_only_if_the_service_is_still_gone_when_it_is_claimed(db, monkeypatch):
    from services.actions import monitor_incidents

    row_id, action = _asked(db)
    # A run sees the service again between the press and the claim: nothing is deleted, no incident closed.
    found_again = am._apply
    monkeypatch.setattr(am, "_apply", lambda *a: am.report(db.cur, db.org, "run-9", [], [], [], ("checkout",)) and found_again(*a))
    assert am.decide(db.user, row_id, True, True) == ("back", "checkout")
    assert db.closed == []
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()
    assert _row(db, "checkout")[2] is None
    # And of a Keep and a Delete pressed together, the one that claims first is the only one that acts.
    monkeypatch.setattr(am, "_apply", found_again)
    _gone_twice(db)
    order = []
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda cur, org, user, act, system=None: order.append("closed"))
    assert am.decide(db.user, row_id, False, True) == ("kept", "checkout")
    assert am.decide(db.user, row_id, True, True) == ("already", "checkout")
    assert order == []


def test_the_reset_stops_when_an_alert_was_attached_to_an_incident_after_the_list_was_shown(db):
    _make(db, "checkout")
    made = _row(db, "checkout")[3]
    incident, chat = _incident(db, made)
    undone = []
    conn = SimpleNamespace(commit=lambda: None, rollback=lambda: undone.append(True))
    (org,) = [o for o in reset.find(db.cur, conn) if o["org_id"] == db.org]
    assert org["incidents"] == [incident]
    # The operator reads the list; meanwhile a real alert is put on the incident.
    db.cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id) "
                   "VALUES (%s, %s, %s, 'datadog', 7)", (db.user, db.org, incident))
    with pytest.raises(RuntimeError, match="run this again"):
        reset.delete(db.cur, conn, org)
    assert undone == [True]
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.org,))
    assert (_count(db, "incidents", [incident]), _count(db, "chat_sessions", [chat]), _count(db, "actions", [made])) == (1, 1, 1)


@pytest.mark.parametrize("was, now", [("completed", "failed"), ("in_progress", "failed"), ("cancelled", "cancelled")])
def test_the_chat_of_a_run_that_did_not_finish_is_not_left_as_completed(db, monkeypatch, was, now):
    import importlib.util
    from pathlib import Path

    import celery_config

    monkeypatch.setattr(celery_config.celery_app, "task", lambda *a, **k: (lambda fn: fn))
    source = Path(am.__file__).parents[2] / "chat" / "background" / "prediscovery_task.py"
    spec = importlib.util.spec_from_file_location("prediscovery_task_for_the_failed_mark", source)
    pre = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pre)
    db.cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title, status) VALUES ('run-1', %s, %s, 'run', %s)",
                   (db.user, db.org, was))
    db.cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title, status) VALUES ('other', %s, %s, 'run', 'completed')",
                   (db.user, db.org))
    pre._mark_auto_monitors_failed("run-1", db.user)
    db.cur.execute("SELECT id, status FROM chat_sessions WHERE id IN ('run-1', 'other') ORDER BY id")
    assert db.cur.fetchall() == [("other", "completed"), ("run-1", now)]
    # Never raises: the run's answer to the person who asked comes after it.
    pre._mark_auto_monitors_failed("run-1", "nobody")


def test_the_result_added_to_the_asker_s_chat_is_marked_as_the_late_reply(db, monkeypatch):
    import importlib

    from utils.auth import stateless_auth
    from utils.db import connection_pool

    task = importlib.import_module("chat.background.task")
    # The module took both by name when it was first imported, which may have been before this test's stand-ins.
    monkeypatch.setattr(task, "db_pool", connection_pool.db_pool)
    monkeypatch.setattr(task, "set_rls_context", stateless_auth.set_rls_context)
    db.cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title, messages) VALUES ('asked', %s, %s, 'mine', %s)",
                   (db.user, db.org, json.dumps([{"sender": "user", "text": "watch everything"}])))
    assert task._append_block_message("asked", db.user, "I set up a monitor: checkout.", late_reply=True) is True
    assert task._append_block_message("asked", db.user, "An ordinary note.") is True
    db.cur.execute("SELECT messages FROM chat_sessions WHERE id = 'asked'")
    assert db.cur.fetchone()[0][1:] == [
        {"sender": "bot", "text": "I set up a monitor: checkout.", "message_number": 2, "late_reply": True},
        {"sender": "bot", "text": "An ordinary note.", "message_number": 3}]
    assert task._append_block_message("no such chat", db.user, "x", late_reply=True) is False


def test_the_buttons_of_a_question_that_was_voided_do_not_answer_the_next_one(db):
    _make(db, "checkout")
    _gone_twice(db)
    am.after_run(db.user, "run-3")
    row_id, first = _button(db)
    assert first
    assert first.isdigit()
    # Found again, then gone twice more: the same row is asked about anew, in a second post.
    am.report(db.cur, db.org, "run-4", [], [], [], ("checkout",))
    _gone_twice(db)
    am.after_run(db.user, "run-6")
    assert len(db.slack.sent) == 2
    again, second = _button(db)
    assert (again, second != first) == (row_id, True)
    # The old post still has its buttons: neither of them counts for the new question.
    assert am.decide(db.user, row_id, False, True, first) == ("asked_again", "checkout")
    assert am.decide(db.user, row_id, True, True, first) == ("asked_again", "checkout")
    assert _row(db, "checkout")[2] is None
    assert am.decide(db.user, row_id, False, True, second) == ("kept", "checkout")


def test_an_answer_is_claimed_only_for_the_asking_it_belongs_to(db):
    # decide() read the row, then the service came back and went again before the claim.
    row_id, _action = _asked(db)
    asked = _button(db)[1]
    assert am._apply(db.user, db.org, row_id, "checkout", _row(db, "checkout")[3], False, "1") == "back"
    assert _row(db, "checkout")[2] is None
    assert am._apply(db.user, db.org, row_id, "checkout", _row(db, "checkout")[3], False, asked) is None
    assert _row(db, "checkout")[2] == "keep"


def test_the_same_name_in_another_account_is_another_system(db):
    from chat.backend.agent.tools import alert_tool as tool

    made = tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "aws 111", "Nothing watched it.", "run-1")
    assert made["status"] == "created"
    # The same one, however the account is spelled: it exists.
    assert tool._create(db.cur, db.org, db.user, "Checkout", "People can pay.", "111", "Nothing watched it.", "run-2")["status"] == "exists"
    assert am.elsewhere(db.cur, db.org, made["alert_id"], "aws 222") == "aws 111"
    # Another account: the run is told to name it apart, and is not told it is watched.
    other = tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "aws 222", "Nothing watched it.", "run-2")
    assert other["status"] == "name taken"
    assert "'checkout (aws 222)'" in other["why"]
    assert "aws 111" in other["why"]
    second = tool._create(db.cur, db.org, db.user, "checkout (aws 222)", "People can pay.", "aws 222", "Nothing watched it.", "run-2")
    assert second["status"] == "created"
    # Each is then counted by its own name.
    am.report(db.cur, db.org, "run-3", [], ["checkout (aws 222)"], [], ("checkout",))
    assert (_row(db, "checkout")[0], _row(db, "checkout (aws 222)")[0]) == (0, 1)
    # A person asking by hand, and a monitor a person made, are answered as before.
    assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.")["status"] == "exists"
    _monitor(db.cur, db.org, db.user, "search")
    assert tool._create(db.cur, db.org, db.user, "search", "Search works.", "aws 222", "Nothing watched it.", "run-2")["status"] == "exists"


def test_one_account_spelled_two_ways_with_other_words_on_both_sides_is_one_place(db):
    from chat.backend.agent.tools import alert_tool as tool

    args = ("People can pay.", "aws 111111111111", "Nothing watched it.", "run-1")
    assert tool._create(db.cur, db.org, db.user, "checkout", *args)["status"] == "created"
    for spelled in ("111111111111 (us-east-1)", "arn:aws:eks:us-east-1:111111111111:cluster/prod"):
        assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", spelled, "Why.", "run-2")["status"] == "exists"
    # Another account in the same region is another place.
    assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "222222222222 (us-east-1)", "Why.",
                        "run-2")["status"] == "name taken"


def test_two_projects_whose_ids_end_in_the_same_number_are_two_places(db):
    from chat.backend.agent.tools import alert_tool as tool

    assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "checkout-prod-123456", "Why.",
                        "run-1")["status"] == "created"
    assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "checkout-test-123456", "Why.",
                        "run-2")["status"] == "name taken"
    assert tool._create(db.cur, db.org, db.user, "checkout", "People can pay.", "gcp checkout-prod-123456", "Why.",
                        "run-2")["status"] == "exists"


# --- an account that could not be read ---------------------------------------------------------------

def _unread(db, run, *accounts, read=()):
    am.report(db.cur, db.org, run, [], [], list(accounts), read=read)
    am.after_run(db.user, run)
    return len(db.slack.sent)


def test_an_account_that_cannot_be_read_is_posted_once_until_it_could_be_read_in_between(db):
    assert _unread(db, "run-1", "aws 111111111111", "prod-cluster") == 1
    text = db.slack.sent[0].text
    assert "could not read *aws 111111111111*, *prod-cluster*" in text
    assert "set up no monitor there" in text
    assert text.endswith("could read them in between.")
    assert db.slack.sent[0].channel == "C-INC"
    # The next days say the same, in either spelling: nothing more is posted.
    assert _unread(db, "run-2", "111111111111", "prod-cluster") == 1
    assert _unread(db, "run-3", "aws 111111111111", "prod-cluster") == 1
    # One more that cannot be read: only that one is posted.
    assert _unread(db, "run-4", "aws 111111111111", "prod-cluster", "gcp shop-1") == 2
    assert "could not read *gcp shop-1* when" in db.slack.sent[1].text
    assert db.slack.sent[1].text.endswith("read it in between.")
    # Read again, then lost again: said again.
    assert _unread(db, "run-5", "prod-cluster", "gcp shop-1", read=("111111111111 (us-east-1)",)) == 2
    assert _unread(db, "run-6", "aws 111111111111", "prod-cluster", "gcp shop-1") == 3
    assert "could not read *aws 111111111111* when" in db.slack.sent[2].text


def _unreadable_rows(db):
    db.cur.execute("SELECT service, session_id FROM auto_monitors WHERE org_id = %s AND kind = 'unreadable' ORDER BY service", (db.org,))
    return db.cur.fetchall()


def test_a_run_that_says_nothing_about_an_account_does_not_make_the_next_one_repeat_the_post(db):
    assert _unread(db, "run-1", "aws 111111111111") == 1
    assert _unread(db, "run-2") == 1
    # An empty name says nothing either.
    assert _unread(db, "run-3", read=("", " . ")) == 1
    # It is still the row of the run that wrote it, so the later ones do not name it in their result.
    assert _unreadable_rows(db) == [("aws 111111111111", "run-1")]
    assert _unread(db, "run-4", "111111111111 (us-east-1)") == 1
    assert _unreadable_rows(db) == [("111111111111 (us-east-1)", "run-4")]
    # Another account that was read says nothing about this one.
    assert _unread(db, "run-5", read=("aws 222222222222",)) == 1
    assert _unread(db, "run-6", "aws 111111111111") == 1


def test_a_service_seen_running_shows_that_its_account_could_be_read(db):
    _make(db, "checkout", account="aws 111111111111", session="run-0")
    _make(db, "search", account="aws 222222222222", session="run-0")
    assert _unread(db, "run-1", "aws 111111111111") == 1
    am.report(db.cur, db.org, "run-2", [], [], [], ("search",))
    assert _unreadable_rows(db) == [("aws 111111111111", "run-1")]
    am.report(db.cur, db.org, "run-3", [], [], [], ("Checkout",))
    assert _unreadable_rows(db) == []
    assert _unread(db, "run-4", "aws 111111111111") == 2


def test_the_accounts_kept_from_earlier_runs_leave_room_for_what_this_run_names(db, monkeypatch):
    monkeypatch.setattr(am, "_IDLE_KEPT", 2)
    assert _unread(db, "run-1", "cluster-a", "cluster-b") == 1
    assert _unread(db, "run-2", "cluster-c") == 2
    rows = _unreadable_rows(db)
    assert len(rows) == 2
    assert ("cluster-c", "run-2") in rows


@pytest.mark.parametrize("how", ["slack fails", "posts off", "no channel"])
def test_an_unreadable_account_nobody_heard_about_is_posted_by_the_next_run(db, how):
    db.slack.fail, db.posts_on, db.channel = how == "slack fails", how != "posts off", None if how == "no channel" else "C-INC"
    assert _unread(db, "run-1", "aws 111111111111") == 0
    db.slack.fail, db.posts_on, db.channel = False, True, "C-INC"
    assert _unread(db, "run-2", "aws 111111111111") == 1
    assert _unread(db, "run-3", "aws 111111111111") == 1


def test_a_run_held_to_one_person_s_access_does_not_say_aurora_lost_an_account(db):
    am.report(db.cur, db.org, "run-1", [], [], ["aws 111111111111"])
    am.after_run(db.user, "run-1", None, True, True)
    assert db.slack.sent == []
    # Aurora's own run then says it, since nobody has heard.
    assert _unread(db, "run-2", "aws 111111111111") == 1


def test_another_organization_s_unreadable_accounts_are_its_own(db):
    assert _unread(db, "run-1", "aws 111111111111") == 1
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.other_org,))
    am.report(db.cur, db.other_org, "run-9", [], [], ["aws 111111111111"])
    db.cur.execute("SELECT asked_at IS NULL FROM auto_monitors WHERE org_id = %s AND kind = 'unreadable'", (db.other_org,))
    assert db.cur.fetchall() == [(True,)]


# --- how many Aurora sets up by itself ---------------------------------------------------------------

def test_aurora_sets_up_monitors_until_its_share_of_the_checks_is_used(db, monkeypatch):
    monkeypatch.setattr(am, "share", lambda: 50)
    assert _make(db, "checkout") is None
    assert _make(db, "search", session="run-2") is None
    assert "The 50 checks" in _make(db, "billing", session="run-3")
    # A monitor a person made does not count, and neither does another organization's.
    _monitor(db.cur, db.org, db.user, "by-hand")
    assert am.used(db.cur, db.org) == 50
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append(text))
    am.after_run(db.user, "run-2", {"user_id": db.user})
    assert "may have 50 checks here, and there is no room for one more" in said[-1]
    # Someone who asks later how it went hears it too.
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(db.user, "run-2")
    assert "there is no room for one more" in am.last_run(db.cur, db.org)["result"]
    # One whose list is saved counts what it has, a paused one nothing.
    action = _row(db, "checkout")[3]
    db.cur.execute("INSERT INTO monitor_checks (action_id, org_id, study_mark, state, commands) "
                   "VALUES (%s, %s, 'm', 'ready', '[1, 2, 3]')", (action, db.org))
    assert am.used(db.cur, db.org) == 28
    assert am.room_left(db.cur, db.org, action) == am.share()  # a list still to come counts for its own parts only
    assert "there is no room for one more" in am.last_run(db.cur, db.org)["result"]
    db.cur.execute("UPDATE actions SET enabled = FALSE WHERE org_id = %s AND name = 'search'", (db.org,))
    assert am.used(db.cur, db.org) == 3
    assert "there is no room for one more" not in am.last_run(db.cur, db.org)["result"]
    assert _make(db, "billing", session="run-3") is None


@pytest.mark.parametrize("has, given, same", [
    ("azure 11111111-2222-3333-4444-555555555555", "11111111-2222-3333-4444-555555555555 (prod)", True),
    ("azure 11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555 (prod)", False),
])
def test_an_azure_subscription_is_one_place_however_it_is_written(has, given, same):
    assert am._same_place(has, given) is same


def test_a_deleted_monitor_is_not_made_again_in_its_account_and_does_not_block_another_account(db):
    from chat.backend.agent.tools import alert_tool as tool

    def create(asset, account):
        return tool._create(db.cur, db.org, db.user, asset, "People can pay.", account, "Nothing watched it.", "run-2")

    assert _make(db, "checkout", account="aws 111111111111") is None
    db.cur.execute("DELETE FROM actions WHERE org_id = %s AND name = 'checkout'", (db.org,))
    # Not under its name, and not under the name a second one would get, however the account is spelled.
    for asset, account in (("checkout", "111111111111"), ("Checkout (111111111111)", "aws 111111111111"),
                           ("checkout (aws 111111111111 (us-east-1))", "111111111111 (us-east-1)")):
        made = create(asset, account)
        assert made["status"] == "skipped"
        assert "It is not made again" in made["why"]
    # The one in another account was never watched: the run is told how to name it, and may then make it.
    other = create("checkout", "aws 222222222222")
    assert other["status"] == "skipped"
    assert "'checkout (aws 222222222222)'" in other["why"]
    assert create("checkout (aws 222222222222)", "aws 222222222222")["status"] == "created"
    assert am.known(db.cur, db.org)[1] == [{"asset": "checkout", "account": "aws 111111111111"}]


def _run_makes(db, asset, account="aws 111111111111"):
    from chat.backend.agent.tools import alert_tool as tool

    return tool._create(db.cur, db.org, db.user, asset, "People can pay.", account, "Nothing watched it.", "run-2")


def test_a_deleted_monitor_named_with_its_account_is_found_under_another_spelling_of_it(db):
    assert _make(db, "checkout (aws 222222222222)", account="aws 222222222222") is None
    db.cur.execute("DELETE FROM actions WHERE org_id = %s", (db.org,))
    for asset, account in (("checkout (222222222222)", "222222222222"), ("Checkout", "222222222222 (us-east-1)")):
        made = _run_makes(db, asset, account)
        assert made["status"] == "skipped"
        assert "as 'checkout (aws 222222222222)'. It is not made again" in made["why"]
    # Neither the one in another account nor a service whose name only begins the same is held back.
    assert _run_makes(db, "checkout", "aws 333333333333")["status"] == "created"
    assert _run_makes(db, "checkout-api", "aws 222222222222")["status"] == "created"


def test_a_deleted_one_in_this_account_counts_before_the_one_of_the_same_name_elsewhere(db):
    assert _make(db, "checkout", account="aws 111111111111") is None
    assert _run_makes(db, "checkout (222222222222)", "222222222222")["status"] == "created"
    db.cur.execute("DELETE FROM actions WHERE org_id = %s", (db.org,))
    # Not "name it with the account": that one was made and deleted too.
    assert "as 'checkout (222222222222)'. It is not made again" in _run_makes(db, "checkout", "aws 222222222222")["why"]


def test_a_percent_or_underscore_in_a_name_matches_only_itself(db):
    assert _make(db, "job_1 (aws 222222222222)", account="aws 222222222222") is None
    db.cur.execute("DELETE FROM actions WHERE org_id = %s", (db.org,))
    assert _run_makes(db, "job_1", "222222222222")["status"] == "skipped"
    for asset in ("job%", "jobx1"):
        assert _run_makes(db, asset, "222222222222")["status"] == "created"


# --- a monitor a person made by hand and deleted -------------------------------------------------------

class _ToolCursor:
    """The test's cursor, whose connection commits and rolls back inside the test's own transaction."""

    def __init__(self, cur, conn):
        self._cur, self.connection = cur, conn

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _delete_on_the_page(db, monkeypatch, action):
    from routes.actions import actions_routes
    from utils.db import connection_pool

    monkeypatch.setattr(actions_routes, "db_pool", SimpleNamespace(get_connection=connection_pool.db_pool.get_admin_connection))
    handler = actions_routes.delete_action
    while hasattr(handler, "__wrapped__"):  # strip the RBAC wrapper (covered by tests/auth)
        handler = handler.__wrapped__
    assert handler(db.user, action) == ("", 204)


def _delete_in_a_chat(db, monkeypatch, action, answer="done"):
    from chat.backend.agent.tools import alert_tool as tool
    from utils.db import connection_pool

    @contextmanager
    def cursor(user_id):
        with connection_pool.db_pool.get_admin_connection() as conn:
            yield _ToolCursor(db.cur, conn), db.org

    monkeypatch.setitem(sys.modules, "chat.backend.agent.tools.cloud_tools", SimpleNamespace(get_state_context=lambda: None))
    monkeypatch.setattr(tool, "_cursor", cursor)
    monkeypatch.setattr(tool, "_allow", lambda *a: None)
    if answer == "done":
        monkeypatch.setattr(tool, "_confirm", lambda *a: None)
    said = json.loads(tool.manage_alert("delete", alert_id=action, user_id=db.user))
    assert said.get("status") == (answer if answer == "done" else None)
    return said


_BY_HAND = pytest.mark.parametrize("delete", [_delete_on_the_page, _delete_in_a_chat])


def _deleted_rows(db):
    db.cur.execute("SELECT service, account, action_id, session_id FROM auto_monitors WHERE org_id = %s AND kind = 'deleted'", (db.org,))
    return db.cur.fetchall()


@_BY_HAND
@pytest.mark.parametrize("switch", ["true", "false"])
def test_a_monitor_a_person_made_and_deleted_is_not_made_again_by_a_run(db, monkeypatch, delete, switch):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", switch)
    action = _monitor(db.cur, db.org, db.user, "Checkout")
    delete(db, monkeypatch, action)
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone() is None
    assert _deleted_rows(db) == [("Checkout", "", None, None)]
    for asset in ("checkout", "CHECKOUT"):
        made = _run_makes(db, asset)
        assert made["status"] == "skipped"
        assert "a person deleted it. It is not made again" in made["why"]
    assert am.known(db.cur, db.org) == ({}, [{"asset": "Checkout", "account": ""}])
    assert am.used(db.cur, db.org) == 0
    # Another service is made, and so is that one in another organization.
    assert _run_makes(db, "billing")["status"] == "created"
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.other_org,))
    assert am.refusal(db.cur, db.other_org, "run-1", "checkout", "aws 111111111111") is None
    assert am.known(db.cur, db.other_org) == ({}, [])


@_BY_HAND
def test_a_person_may_make_it_again_by_hand_and_delete_it_again(db, monkeypatch, delete):
    from chat.backend.agent.tools import alert_tool as tool

    delete(db, monkeypatch, _monitor(db.cur, db.org, db.user, "checkout"))
    again = tool._create(db.cur, db.org, db.user, "Checkout", "People can pay.")
    assert again["status"] == "created"
    assert _run_makes(db, "checkout")["status"] == "exists"
    delete(db, monkeypatch, again["alert_id"])
    assert len(_deleted_rows(db)) == 1
    assert _run_makes(db, "checkout")["status"] == "skipped"


@_BY_HAND
def test_a_monitor_aurora_made_keeps_its_own_row_when_a_person_deletes_it(db, monkeypatch, delete):
    _make(db, "checkout", account="aws 111111111111")
    # Renamed or not: the row knows it by its id.
    db.cur.execute("UPDATE actions SET name = 'Checkout API' WHERE org_id = %s", (db.org,))
    delete(db, monkeypatch, _row(db, "checkout")[3])
    assert _deleted_rows(db) == []
    assert am.known(db.cur, db.org)[1] == [{"asset": "checkout", "account": "aws 111111111111"}]


def test_an_action_that_is_no_monitor_leaves_nothing_behind(db, monkeypatch):
    action = _monitor(db.cur, db.org, db.user, "weekly report")
    db.cur.execute("UPDATE actions SET trigger_config = '{\"interval_seconds\": 86400}' WHERE id = %s", (action,))
    _delete_on_the_page(db, monkeypatch, action)
    assert _deleted_rows(db) == []


def test_a_delete_goes_through_when_it_cannot_be_remembered(db, monkeypatch):
    action = _monitor(db.cur, db.org, db.user, "checkout")
    db.cur.execute("ALTER TABLE auto_monitors RENAME TO auto_monitors_away")
    _delete_on_the_page(db, monkeypatch, action)
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone() is None


def test_a_delete_that_did_not_happen_is_not_remembered(db, monkeypatch):
    from chat.backend.agent.tools import alert_tool as tool

    action = _monitor(db.cur, db.org, db.user, "checkout")
    # Someone changes the monitor while the question is open.
    monkeypatch.setattr(tool, "_confirm", lambda *a: db.cur.execute(
        "UPDATE actions SET instructions = 'Another sentence.' WHERE id = %s", (action,)))
    assert "Nothing was changed" in _delete_in_a_chat(db, monkeypatch, action, "refused")["error"]
    assert _deleted_rows(db) == []


def test_the_reset_forgets_what_people_deleted_and_lists_it_as_no_monitor(db, monkeypatch):
    _delete_on_the_page(db, monkeypatch, _monitor(db.cur, db.org, db.user, "checkout"))
    conn = SimpleNamespace(commit=lambda: None)
    (org,) = [o for o in reset.find(db.cur, conn) if o["org_id"] == db.org]
    assert (org["monitors"], org["names"], org["rows"]) == ([], [], 1)
    reset.delete(db.cur, conn, org)
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.org,))
    assert _deleted_rows(db) == []
    assert _run_makes(db, "checkout")["status"] == "created"


def test_the_result_does_not_say_go_on_when_the_checks_are_used_up():
    made = [("checkout", "")]
    assert "ask me again to go on" in am.result_text(made, [], [], False)
    assert "ask me again to go on" not in am.result_text(made, [], [], False, True)
