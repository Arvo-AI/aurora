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
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda user, action: d.closed.append(action))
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
    assert (accounts, deleted) == ({}, ["checkout"])


def test_one_run_makes_ten_at_most_and_the_next_run_goes_on(db):
    for n in range(am.MAX_NEW_PER_RUN):
        assert _make(db, "svc-%d" % n) is None
    assert "has made its 10 monitors" in _make(db, "one-more")
    assert _make(db, "one-more", session="run-2") is None


def test_the_run_is_told_which_monitors_it_made_and_where(db):
    _make(db, "checkout", account="aws 111")
    by_a_person = _monitor(db.cur, db.org, db.user, "billing")
    accounts, deleted = am.known(db.cur, db.org)
    assert list(accounts.values()) == [{"account": "aws 111", "why": "Nothing watched it."}]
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
        "*checkout* in aws 111 seems to be gone: Aurora has not found it on two days in a row.",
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
    assert db.slack.sent == []
    # Either may be the longer spelling, and a full stop after it is not part of it.
    am.report(db.cur, db.org, "run-3", [], ["checkout"], ["111."])
    assert _row(db, "checkout")[0] == 1
    # The id counts as a whole word: another account that only contains it is another account.
    _a_day_later(db)
    am.report(db.cur, db.org, "run-4", [], ["checkout"], ["aws 1112", "cluster-aws 111x"])
    assert _row(db, "checkout")[0] == 2


def test_a_miss_from_long_ago_is_not_the_day_before(db):
    _make(db, "checkout")
    am.report(db.cur, db.org, "run-2", [], ["checkout"], [])
    db.cur.execute("UPDATE auto_monitors SET missed_at = missed_at - INTERVAL '30 days' WHERE org_id = %s", (db.org,))
    am.report(db.cur, db.org, "run-3", [], ["checkout"], [])
    am.after_run(db.user, "run-3")
    assert _row(db, "checkout")[:2] == (1, False)
    assert db.slack.sent == []


def test_a_delete_that_cannot_close_the_incident_deletes_nothing_and_the_question_stands(db, monkeypatch):
    from services.actions import monitor_incidents

    row_id, action = _asked(db)
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda user, act: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        am.decide(db.user, row_id, True, True)
    assert _row(db, "checkout")[2:] == (None, action)
    db.cur.execute("SELECT 1 FROM actions WHERE id = %s", (action,))
    assert db.cur.fetchone()
    assert db.audit == []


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

def test_the_channel_hears_what_was_made_and_why_and_what_was_idle(db):
    _make(db, "checkout", why="Takes payments; nothing watched it.")
    am.report(db.cur, db.org, "run-1", [{"service": "old-batch", "why": "no runs since May"}, "quiet-queue"], [],
              ["cluster-9"])
    am.after_run(db.user, "run-1")
    (post,) = db.slack.sent
    assert post.text.splitlines() == [
        "After today's discovery, Aurora set up a monitor for a service nothing was watching:",
        "• *checkout*: Takes payments; nothing watched it.",
        "Left alone, no activity in 7 days: old-batch (no runs since May); quiet-queue. To watch one anyway, tell Aurora to watch it by name.",
        "Could not check: cluster-9.",
        "Don't want one? Delete it on the Monitoring page and Aurora will not make it again.",
    ]


def test_a_name_the_model_wrote_with_a_nul_in_it_is_still_stored(db):
    assert _make(db, "checkout", account="aws\x00 111", why="Takes\x00 payments.") is None
    done = am.report(db.cur, db.org, "run-1", [{"service": "old\x00-batch", "why": "no\x00 runs"}], ["gone\x00-svc"], ["acct\x00-9"])
    assert done == {"status": "saved", "idle": 1, "gone_counted": 0}
    db.cur.execute("SELECT kind, service, account, why FROM auto_monitors WHERE org_id = %s ORDER BY kind", (db.org,))
    assert db.cur.fetchall() == [("idle", "old-batch", "", "no runs"), ("monitor", "checkout", "aws 111", "Takes payments."),
                                 ("unreadable", "acct-9", "", "")]


def test_the_person_who_asked_is_answered_even_when_slack_hears_nothing(db, monkeypatch):
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append((reply["session_id"], text)))
    db.channel = None
    reply = {"user_id": db.user, "session_id": "chat-1", "source": ""}
    am.after_run(db.user, "run-0", reply)
    _make(db, "checkout")
    am.after_run(db.user, "run-1", reply, False)
    assert said == [
        ("chat-1", "I looked at what is connected and found nothing that needs a new monitor."),
        ("chat-1", "I set up a monitor: checkout. It is on the Monitoring page. I could not finish, so there may "
                   "be more: ask me again to go on.")]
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

def _asked(db):
    _make(db, "checkout")
    _gone_twice(db)
    am.after_run(db.user, "run-3")
    return db.slack.sent[-1].blocks[1]["elements"][0]["value"], _row(db, "checkout")[3]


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
    monkeypatch.delenv("AUTO_MONITORS_ENABLED", raising=False)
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
    monkeypatch.delenv("AUTO_MONITORS_ENABLED", raising=False)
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
    assert rows == [{"id": made, "made_by_aurora": True, "made_why": "Nothing watched the checkout API."}, {"id": persons}]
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


def test_a_result_is_promised_in_slack_only_when_it_will_be_posted_there(db, monkeypatch):
    from utils.auth import stateless_auth

    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user: db.org)
    assert am.will_post(db.user) is True
    db.posts_on = False
    assert am.will_post(db.user) is False
    db.posts_on, db.channel = True, None
    assert am.will_post(db.user) is False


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
    monkeypatch.setattr(monitor_incidents, "close_for_deleted", lambda user, act: order.append("closed"))
    assert am.decide(db.user, row_id, False, True) == ("kept", "checkout")
    assert am.decide(db.user, row_id, True, True) == ("already", "checkout")
    assert order == []
