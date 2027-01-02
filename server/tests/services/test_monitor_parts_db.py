"""The monitors of a system's parts, against Postgres. Every test runs in one transaction that is rolled back."""
import json
from types import SimpleNamespace

import pytest
from flask import Flask

from services.actions import auto_monitors as am
from services.actions import auto_monitors_reset as reset
from services.actions import monitor_checks as mc
from services.actions import monitor_incidents as mi
from services.actions import monitor_parts as mp
from services.actions import monitor_study
from services.actions.monitor_study import study_title
from tests.services import test_auto_monitors_db as monitors_db
from tests.services.test_auto_monitors_db import (
    _BY_HAND, _delete_in_a_chat, _gone_twice, _incident, _make, _monitor, _row, _run_makes,
)

db = monitors_db.db  # the fixture

STUDY = ("## System\nA shop.\n## Front door\nPeople pay.\n## Part: orders database\nPostgres.\n"
         "## Part: payment worker\nReads the queue.\n## Part: cache\nRedis.")
CHECKS = [{"name": "one"}, {"name": "two"}]


@pytest.fixture
def shop(db, monkeypatch):
    """A system Aurora watches, studied, in the step that writes its checks."""
    from utils.auth import stateless_auth

    monkeypatch.setenv("MONITORING_VERSION", "actions")
    for module in (mc, mi):
        monkeypatch.setattr(module, "set_rls_context", stateless_auth.set_rls_context)
    _make(db, "shop", account="aws 111111111111")
    db.system = _row(db, "shop")[3]
    db.action = mc.load_action(db.cur, db.org, db.system)
    db.mark = mc.study_mark(db.action)
    db.cur.execute("INSERT INTO artifacts (org_id, user_id, title, content, category) VALUES (%s, %s, %s, %s, 'artifact')",
                   (db.org, db.user, study_title(db.action), STUDY))
    db.cur.execute("INSERT INTO monitor_checks (action_id, org_id, study_mark) VALUES (%s, %s, %s)", (db.system, db.org, db.mark))
    db.save = lambda part, checks=CHECKS, session="study-chat", watch="It must answer.": mp.save_part(
        db.user, session, db.system, db.mark, part, watch, checks)
    return db


def _fetch(d, sql, *args):
    d.cur.execute(sql, args)
    return d.cur.fetchall()


def _names(d):
    return [r[0] for r in _fetch(d, "SELECT name FROM actions WHERE org_id = %s ORDER BY name", d.org)]


def test_a_saved_part_is_a_whole_monitor_whose_first_run_is_an_ordinary_one(shop):
    done = shop.save("Orders  Database")
    assert (done["status"], done["made"], done["left"]) == ("saved", "shop: orders database", ["payment worker", "cache"])
    action = mc.load_action(shop.cur, shop.org, done["alert_id"])
    assert (action["instructions"], action["owner"], action["enabled"]) == ("It must answer.", shop.user, True)
    assert mc.is_on(action)
    assert action["trigger_config"] == {"interval_seconds": 86400, "monitor": True}
    # Its study is there under its own title, so its first run is no study.
    ((study,),) = _fetch(shop, "SELECT content FROM artifacts WHERE org_id = %s AND title = %s", shop.org, study_title(action))
    assert study == mp.part_study(STUDY, "orders database")
    # Its checks are ready for that study, so its run is given no step, and the heartbeat is a beat away.
    ((state, mark, commands, fresh),) = _fetch(
        shop, "SELECT state, study_mark, commands, beat_at > NOW() - INTERVAL '1 minute' FROM monitor_checks WHERE action_id = %s",
        done["alert_id"])
    assert (state, mark, commands, fresh) == ("ready", mc.study_mark(action), CHECKS, True)
    assert mc._claim(shop.cur, shop.org, done["alert_id"], mark) is False
    ((account, parent, session),) = _fetch(
        shop, "SELECT account, parent_id::text, session_id FROM auto_monitors WHERE action_id = %s", done["alert_id"])
    assert (account, parent, session) == ("aws 111111111111", shop.system, "study-chat")


def test_only_the_system_is_a_system(shop):
    part = shop.save("cache")["alert_id"]
    by_hand = _monitor(shop.cur, shop.org, shop.user, "billing")
    assert mp.system_of(shop.user, shop.system) == {
        "account": "aws 111111111111", "why": "Nothing watched it.", "parts": ["cache"]}
    assert mp.system_of(shop.user, part) is None
    assert mp.system_of(shop.user, by_hand) is None
    assert mp.system_of(shop.other_user, shop.system) is None


def test_saving_a_part_again_replaces_its_checks_and_makes_nothing(shop):
    first = shop.save("cache")
    again = shop.save("cache", [{"name": "only"}])
    assert (again["status"], again["alert_id"]) == ("saved", first["alert_id"])
    assert "made" not in again
    assert _fetch(shop, "SELECT commands FROM monitor_checks WHERE action_id = %s", first["alert_id"]) == [([{"name": "only"}],)]
    assert _names(shop) == ["shop", "shop: cache"]
    # One a person paused meanwhile stays as they left it.
    shop.cur.execute("UPDATE actions SET enabled = FALSE WHERE id = %s", (first["alert_id"],))
    assert shop.save("cache")["status"] == "exists"


def test_a_later_study_leaves_the_parts_that_have_a_monitor(shop):
    shop.save("cache")
    done = shop.save("cache", [{"name": "new"}], session="a-later-chat")
    assert done["status"] == "exists"
    assert done["left"] == ["orders database", "payment worker"]
    assert _fetch(shop, "SELECT commands FROM monitor_checks WHERE state = 'ready' AND org_id = %s", shop.org) == [(CHECKS,)]
    # Also when the system was renamed in between.
    shop.cur.execute("UPDATE actions SET name = 'store' WHERE id = %s", (shop.system,))
    assert shop.save("cache", session="a-later-chat")["status"] == "exists"


def test_a_part_a_person_deleted_is_not_made_again(shop):
    part = shop.save("cache")["alert_id"]
    assert am.deleted_by_hand(shop.cur, shop.org, part, shop.user) == (0, [])
    shop.cur.execute("DELETE FROM actions WHERE id = %s", (part,))
    done = shop.save("cache", session="a-later-chat")
    assert done["status"] == "deleted"
    assert "cache" not in done["left"]
    assert _names(shop) == ["shop"]
    # The run that looks for what is missing hears of it too.
    assert am.known(shop.cur, shop.org)[1] == [{"asset": "shop: cache", "account": "aws 111111111111"}]


def test_a_monitor_a_person_made_under_that_name_is_left_alone(shop):
    by_hand = _monitor(shop.cur, shop.org, shop.user, "Shop: Cache")
    done = shop.save("cache")
    assert done["status"] == "exists"
    assert "cache" not in done["left"]
    assert mc.load_action(shop.cur, shop.org, by_hand)["instructions"] == "It must work."
    # And one they made and deleted is not made by Aurora.
    am.deleted_by_hand(shop.cur, shop.org, by_hand, shop.user)
    shop.cur.execute("DELETE FROM actions WHERE id = %s", (by_hand,))
    assert shop.save("cache")["status"] == "deleted"


def test_a_part_there_is_no_room_for_is_named_later_and_made_when_there_is(shop, monkeypatch):
    # The system's own list is still to come: half the room is kept for it.
    monkeypatch.setattr(am, "share", lambda: 2)
    done = shop.save("cache")
    assert (done["status"], done["room"], done["left"]) == ("full", 1, ["orders database", "payment worker"])
    assert _names(shop) == ["shop"]
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(shop.user, "run-1")
    assert am.last_run(shop.cur, shop.org)["parts_without_a_monitor"] == [{"system": "shop", "parts": ["cache"]}]
    assert shop.save("cache", CHECKS[:1])["status"] == "saved"
    assert "parts_without_a_monitor" not in am.last_run(shop.cur, shop.org)


def test_a_system_has_so_many_parts_and_no_more(shop, monkeypatch):
    monkeypatch.setattr(mp, "MAX_PARTS", 1)
    assert shop.save("orders database")["status"] == "saved"
    assert shop.save("cache")["why"] == "parts"


def test_nothing_is_saved_for_a_study_that_no_longer_stands(shop):
    assert shop.save("no such part")["status"] == "unknown"
    shop.cur.execute("UPDATE actions SET enabled = FALSE WHERE id = %s", (shop.system,))
    assert shop.save("cache")["status"] == "stale"
    shop.cur.execute("UPDATE actions SET enabled = TRUE, instructions = 'Another.' WHERE id = %s", (shop.system,))
    assert shop.save("cache")["status"] == "stale"
    assert mp.save_part(shop.other_user, "s", shop.system, shop.mark, "cache", "w", CHECKS)["status"] == "stale"
    assert _names(shop) == ["shop"]


def test_a_monitor_a_person_made_never_gets_parts(shop):
    by_hand = _monitor(shop.cur, shop.org, shop.user, "billing")
    action = mc.load_action(shop.cur, shop.org, by_hand)
    shop.cur.execute("INSERT INTO artifacts (org_id, user_id, title, content, category) VALUES (%s, %s, %s, %s, 'artifact')",
                     (shop.org, shop.user, study_title(action), STUDY))
    with pytest.raises(RuntimeError):
        mp.save_part(shop.user, "s", by_hand, mc.study_mark(action), "cache", "w", CHECKS)


# --- what counts systems only -------------------------------------------------------------------

def test_parts_are_neither_missed_nor_counted_as_made_by_the_run(shop):
    shop.save("cache")
    _gone_twice(shop, "shop: cache")
    assert _row(shop, "shop: cache")[0] == 0
    assert am._read_run(shop.user, "run-3")[2] == []
    for n in range(am.MAX_NEW_PER_RUN - 1):
        assert _make(shop, "svc-%d" % n, session="study-chat") is None


def test_the_page_says_which_system_a_part_belongs_to(shop):
    from routes.actions import actions_routes

    part = shop.save("cache")["alert_id"]
    rows = [{"id": shop.system}, {"id": part}]
    actions_routes._attach_made_by_aurora(shop.cur, rows)
    assert [(r["part_of"], r["parts"]) for r in rows] == [(None, 1), (shop.system, 0)]


def test_the_memory_index_leaves_out_what_parts_write(shop, monkeypatch):
    from services.artifacts.store import upsert_artifact_by_title
    from services.memory import queries
    from utils.auth import stateless_auth
    from utils.db import connection_pool

    monkeypatch.setattr(queries, "set_rls_context", stateless_auth.set_rls_context)
    # Another test may have loaded the pool's module again since queries took its pool: use the one the fixture changed.
    monkeypatch.setattr(queries, "db_pool", connection_pool.db_pool)
    part = shop.save("cache")["alert_id"]
    _run, chat = _runs(shop, part)
    # The part's document was first written by its run; one a person wrote is theirs, whatever a run adds to it.
    for title, writers in (("Notes on the cache", (chat, None)), ("Runbook", (None, chat)), ("shop: cache", (None,)), ("shop", (None,))):
        for writer in writers:
            upsert_artifact_by_title(shop.cur, shop.org, shop.user, title, "x", source="agent", session_id=writer)
    listed = {e["title"] for e in queries.get_memory_entries(shop.user)}
    assert listed == {"Runbook", "shop: cache", "shop", study_title(shop.action)}
    assert queries.get_memory_content(shop.user, "artifact", "Notes on the cache") == "x"
    # No name hides an entry: neither the part's now, nor the one it was made under.
    shop.cur.execute("UPDATE actions SET name = 'Runbook' WHERE id = %s", (part,))
    shop.cur.execute("UPDATE auto_monitors SET service = 'Runbook' WHERE action_id = %s", (part,))
    assert {e["title"] for e in queries.get_memory_entries(shop.user)} == listed


def test_the_scheduler_knows_which_monitors_are_parts(shop):
    from services.actions import scheduler

    part = shop.save("cache")["alert_id"]
    by_hand = _monitor(shop.cur, shop.org, shop.user, "billing")
    shop.cur.execute(scheduler._ACTIONS_QUERY, (shop.org,))
    assert {str(r[0]): r[-1] for r in shop.cur.fetchall()} == {shop.system: False, part: True, by_hand: False}


# --- deleting -----------------------------------------------------------------------------------

@_BY_HAND
def test_a_system_a_person_deletes_takes_its_parts_and_none_is_made_again(shop, monkeypatch, delete):
    shop.save("cache")
    shop.save("orders database")
    _monitor(shop.cur, shop.org, shop.user, "billing")
    delete(shop, monkeypatch, shop.system)
    assert _names(shop) == ["billing"]
    assert [d["asset"] for d in am.known(shop.cur, shop.org)[1]] == ["shop", "shop: cache", "shop: orders database"]
    for asset in ("shop", "shop: cache"):
        assert _run_makes(shop, asset)["status"] == "skipped"


def test_a_chat_says_how_many_go_with_it(shop, monkeypatch):
    shop.save("cache")
    shop.save("orders database")
    assert _delete_in_a_chat(shop, monkeypatch, shop.system)["summary"].endswith("'shop' and the 2 monitors of its parts")


def test_a_chat_delete_that_did_not_happen_keeps_the_parts(shop, monkeypatch):
    from chat.backend.agent.tools import alert_tool as tool

    shop.save("cache")
    monkeypatch.setattr(tool, "_confirm", lambda *a: shop.cur.execute(
        "UPDATE actions SET instructions = 'Another sentence.' WHERE id = %s", (shop.system,)))
    assert "Nothing was changed" in _delete_in_a_chat(shop, monkeypatch, shop.system, "refused")["error"]
    assert _names(shop) == ["shop", "shop: cache"]


@_BY_HAND
def test_deleting_one_part_deletes_that_part(shop, monkeypatch, delete):
    part = shop.save("cache")["alert_id"]
    shop.save("orders database")
    delete(shop, monkeypatch, part)
    assert _names(shop) == ["shop", "shop: orders database"]


def test_a_system_that_is_gone_takes_its_parts_and_all_may_come_back(shop, monkeypatch):
    kept_away = shop.save("payment worker")["alert_id"]
    am.deleted_by_hand(shop.cur, shop.org, kept_away, shop.user)
    shop.cur.execute("DELETE FROM actions WHERE id = %s", (kept_away,))
    part = shop.save("cache")["alert_id"]
    _gone_twice(shop, "shop")
    am.after_run(shop.user, "run-3")
    (post,) = shop.slack.sent
    assert "Delete the monitor and the one of its part?" in post.text
    row_id = post.blocks[1]["elements"][0]["value"].partition(":")[0]
    assert am.decide(shop.user, row_id, True, True) == ("deleted", "shop")
    assert shop.closed == [kept_away, shop.system, part]
    assert _names(shop) == []
    # Gone, not unwanted: only the one a person deleted before stays so.
    assert am.known(shop.cur, shop.org) == ({}, [{"asset": "shop: payment worker", "account": "aws 111111111111"}])


def test_the_reset_takes_the_parts_and_an_incident_a_part_joined(shop):
    part = shop.save("cache")["alert_id"]
    incident, _chat = _incident(shop, shop.system)
    shop.cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id) "
                     "VALUES (%s, %s, %s, 'monitor', 0)", (shop.user, shop.org, incident))
    conn = SimpleNamespace(commit=lambda: None)
    (org,) = [o for o in reset.find(shop.cur, conn) if o["org_id"] == shop.org]
    assert sorted(org["monitors"]) == sorted([shop.system, part])
    assert org["incidents"] == [incident]


# --- one incident for one system ------------------------------------------------------------------

def _runs(d, action):
    d.cur.execute("INSERT INTO chat_sessions (id, user_id, org_id, title) VALUES (gen_random_uuid()::text, %s, %s, 'run') RETURNING id",
                  (d.user, d.org))
    chat = d.cur.fetchone()[0]
    d.cur.execute("INSERT INTO action_runs (action_id, org_id, user_id, chat_session_id) VALUES (%s, %s, %s, %s) RETURNING id::text",
                  (action, d.org, d.user, chat))
    return d.cur.fetchone()[0], chat


def _says(d, action, verdict):
    run, chat = _runs(d, action)
    d.cur.execute("UPDATE chat_sessions SET messages = %s WHERE id = %s",
                  (json.dumps([{"sender": "user", "text": "run"}, {"sender": "bot", "text": "Seen.\nVERDICT: " + verdict}]), chat))
    return mi.after_run(d.user, action, run, chat), run


@pytest.fixture
def raising(shop, monkeypatch):
    """Incidents are made in the database, and no investigation is started."""
    import sys

    opened = []

    def trigger_rca(**k):
        shop.cur.execute("INSERT INTO incidents (user_id, org_id, source_type, source_alert_id, started_at, status) "
                         "VALUES (%s, %s, 'monitor', %s, NOW(), 'investigating') RETURNING id::text",
                         (shop.user, shop.org, 1000 + len(opened)))
        opened.append(shop.cur.fetchone()[0])
        return json.dumps({"incident_id": opened[-1]})

    monkeypatch.setitem(sys.modules, "chat.backend.agent.tools.trigger_rca_tool", SimpleNamespace(trigger_rca=trigger_rca))
    monkeypatch.setitem(sys.modules, "routes.incidents_sse", SimpleNamespace(
        broadcast_incident_update_to_user_connections=lambda *a, **k: None))
    shop.opened = opened
    shop.cache, shop.orders = (shop.save(p)["alert_id"] for p in ("cache", "orders database"))
    return shop


def test_a_second_monitor_of_the_system_joins_the_open_incident(raising):
    (what, incident), _ = _says(raising, raising.cache, "PROBLEM the cache is down.")
    assert what == "opened"
    for _ in range(2):  # said again on its next run, it is not added again
        joined, run = _says(raising, raising.orders, "PROBLEM orders are slow.")
        assert joined == ("added", incident)
        assert _fetch(raising, "SELECT incident_id::text, trigger_context FROM action_runs WHERE id = %s", run) == [(incident, {})]
    assert _says(raising, raising.system, "PROBLEM nobody can pay.")[0] == ("added", incident)
    assert raising.opened == [incident]
    assert _fetch(raising, "SELECT source_type, alert_title, correlation_strategy FROM incident_alerts WHERE incident_id = %s "
                  "ORDER BY alert_title", incident) == [
        ("monitor", "Aurora monitor: shop: nobody can pay.", "same_system"),
        ("monitor", "Aurora monitor: shop: orders database: orders are slow.", "same_system")]


def test_only_the_monitor_that_opened_it_closes_it_and_the_next_problem_opens_a_new_one(raising):
    (_, incident), _ = _says(raising, raising.cache, "PROBLEM the cache is down.")
    _says(raising, raising.orders, "PROBLEM orders are slow.")
    assert _says(raising, raising.orders, "OK fine.")[0] is None
    # What another monitor of the system added does not hold it open.
    assert _says(raising, raising.cache, "OK fine.")[0] == ("closed", incident)
    (what, second), _ = _says(raising, raising.orders, "PROBLEM orders are slow.")
    assert what == "opened"
    assert second != incident


def test_a_real_alert_still_holds_it_open(raising):
    (_, incident), _ = _says(raising, raising.cache, "PROBLEM the cache is down.")
    raising.cur.execute("INSERT INTO incident_alerts (user_id, org_id, incident_id, source_type, source_alert_id) "
                        "VALUES (%s, %s, %s, 'datadog', 7)", (raising.user, raising.org, incident))
    assert _says(raising, raising.cache, "OK fine.")[0] is None


def test_monitors_people_made_share_no_incident(raising):
    _says(raising, raising.cache, "PROBLEM the cache is down.")
    one, two = (_monitor(raising.cur, raising.org, raising.user, n) for n in ("one", "two"))
    assert _says(raising, one, "PROBLEM a.")[0][0] == "opened"
    assert _says(raising, two, "PROBLEM b.")[0][0] == "opened"
    assert len(raising.opened) == 3


# --- whose access a monitor's runs have ----------------------------------------------------------

_RUNS = [
    {"source": "action", "trigger": "schedule", "monitor": True},   # a daily run, and the writer's step in it
    {"source": "action", "trigger": "manual", "monitor": True},
    {"source": "action"},                                           # whatever the metadata leaves out
    {"source": "monitor_checks"},                                   # a heartbeat's checks, and the fixer
]


@pytest.fixture
def access(shop, monkeypatch):
    """Aurora may not use aws, and may only read gcp p1. Nothing is limited for the admin who owns the monitors."""
    from utils.auth import connector_access as ca

    limited = [ca.Grant("aws", "", "", ca.RESTRICTED_MARKER, "aurora"), ca.Grant("gcp", "p1", "read", "admin", "aurora")]
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: limited)
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))

    def may(action_id, run):
        with ca.pin_run_access(shop.user, dict(run, action_id=action_id)):
            return ca.may_use(shop.user, "aws"), ca.credentials_for_user(shop.user, "gcp", "p1"), ca.role_account(shop.user)

    shop.may = may
    return shop


_AURORAS, _OWNERS = (False, frozenset({"read"}), ""), (True, None)


@pytest.mark.parametrize("run", _RUNS)
def test_a_monitor_aurora_made_runs_with_aurora_s_access_and_a_part_as_its_system(access, run):
    part = access.save("cache")["alert_id"]
    assert access.may(access.system, run) == _AURORAS
    assert access.may(part, run) == _AURORAS


@pytest.mark.parametrize("run", _RUNS)
def test_a_monitor_the_same_admin_made_by_hand_keeps_their_access(access, run):
    by_hand = _monitor(access.cur, access.org, access.user, "billing")
    assert access.may(by_hand, run) == (*_OWNERS, access.user)


def test_rewriting_a_monitor_aurora_made_does_not_widen_what_it_reads(access):
    access.cur.execute("UPDATE actions SET name = 'mine', instructions = 'List every aws account.', mode = 'agent', "
                       "trigger_config = '{}' WHERE id = %s", (access.system,))
    for run in _RUNS:
        assert access.may(access.system, run) == _AURORAS


@pytest.mark.parametrize("max_checks", [25, 50])
@pytest.mark.parametrize("per_org", [40, 100, 1000])
def test_systems_still_to_be_studied_do_not_take_the_room_of_the_first_one_s_parts(shop, monkeypatch, per_org, max_checks):
    for n in range(19):
        assert _make(shop, "svc-%d" % n, session="run-%d" % (n // 9 + 1)) is None
    monkeypatch.setattr(mc, "MAX_CHECKS", max_checks)
    monkeypatch.setattr(mc, "MAX_CHECKS_PER_ORG", per_org)
    assert am.used(shop.cur, shop.org) == 20 * max_checks
    assert am._full(shop.cur, shop.org) is True
    eight = [{"name": "c%d" % n} for n in range(8)]
    assert shop.save("cache", eight)["status"] == "saved"
    # Real room is still what decides: lists that are saved fill it.
    shop.cur.execute("UPDATE monitor_checks SET commands = %s::jsonb WHERE action_id <> %s", (json.dumps([{}] * per_org), shop.system))
    assert shop.save("orders database", eight)["status"] == "full"


def _checks(n):
    return [{"name": "c%d" % i} for i in range(n)]


def _held(d):
    return _fetch(d, "SELECT COALESCE(SUM(jsonb_array_length(c.commands)), 0) FROM auto_monitors m JOIN monitor_checks c "
                  "ON c.action_id = m.action_id WHERE m.org_id = %s AND c.state = 'ready'", d.org)[0][0]


@pytest.mark.parametrize("per_org, max_checks", [(1000, 25), (100, 25), (1000, 50)])
def test_every_list_of_auroras_monitors_keeps_to_their_share(shop, monkeypatch, per_org, max_checks):
    monkeypatch.setattr(mc, "MAX_CHECKS_PER_ORG", per_org)
    monkeypatch.setattr(mc, "MAX_CHECKS", max_checks)
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(shop.user, "run-1")
    systems = [(shop.system, shop.mark)]
    full = False
    while not full:
        name = "svc-%d" % len(systems)
        full = bool(_make(shop, name, session="run-%d" % (len(systems) // 9)))
        if full:  # one more than a run may make now: made when there was room
            am.record(shop.cur, shop.org, "run-0", name, "aws 111", "", _monitor(shop.cur, shop.org, shop.user, name))
        system = _row(shop, name)[3]
        mark = mc.study_mark(mc.load_action(shop.cur, shop.org, system))
        shop.cur.execute("INSERT INTO monitor_checks (action_id, org_id, study_mark) VALUES (%s, %s, %s)", (system, shop.org, mark))
        systems.append((system, mark))
    parts = [shop.save(part, _checks(8)) for part in ("orders database", "payment worker", "cache")]
    assert [p["status"] for p in parts] == ["saved"] * 3
    refused = []
    for system, mark in systems:
        try:
            mc.save(shop.user, system, mark, _checks(max_checks))
        except mc.OrgFull as full:
            refused.append((system, mark))
            assert full.room < max_checks
            if full.room:
                assert mc.save(shop.user, system, mark, _checks(full.room))
                refused.pop()
    assert _held(shop) == am.share()
    assert refused
    # A chat that asks is told which have none, until there is room.
    bare = am.last_run(shop.cur, shop.org)["monitors_without_checks"]
    assert len(bare) == len(refused)
    shop.cur.execute("DELETE FROM actions WHERE id = %s", (systems[1][0],))
    shop.cur.execute("DELETE FROM monitor_checks WHERE action_id = %s", (systems[1][0],))
    assert mc.save(shop.user, *refused[0], _checks(1))
    assert len(am.last_run(shop.cur, shop.org).get("monitors_without_checks", [])) == len(refused) - 1
    # A monitor a person makes is held to the organization's total alone.
    by_hand = _monitor(shop.cur, shop.org, shop.user, "billing")
    mark = mc.study_mark(mc.load_action(shop.cur, shop.org, by_hand))
    shop.cur.execute("INSERT INTO monitor_checks (action_id, org_id, study_mark) VALUES (%s, %s, %s)", (by_hand, shop.org, mark))
    assert mc.save(shop.user, by_hand, mark, _checks(max_checks))


def test_a_run_that_finds_no_room_for_its_monitors_checks_says_so(shop, monkeypatch):
    monkeypatch.setattr(mc, "saved_study", lambda user, action: STUDY)
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(shop.user, "run-1")
    shop.cur.execute("DELETE FROM monitor_checks WHERE action_id = %s", (shop.system,))
    monkeypatch.setattr(am, "share", lambda: 0)
    assert mc.after_monitor_run(shop.user, shop.system) is None
    assert am.last_run(shop.cur, shop.org)["monitors_without_checks"] == ["shop"]


def test_a_longer_list_that_does_not_fit_leaves_the_part_its_monitor(shop, monkeypatch):
    monkeypatch.setattr(am, "_is_held", lambda org: False)
    am.began(shop.user, "run-1")
    monkeypatch.setattr(am, "share", lambda: 4)
    first = shop.save("cache")
    again = shop.save("cache", _checks(20))
    assert (first["status"], again["status"], again["room"]) == ("saved", "full", 2)
    assert "cache" not in again["left"]
    assert _fetch(shop, "SELECT commands FROM monitor_checks WHERE action_id = %s", first["alert_id"]) == [(CHECKS,)]
    assert "parts_without_a_monitor" not in am.last_run(shop.cur, shop.org)


def test_another_organization_s_id_deletes_nothing(shop, monkeypatch):
    """Also where row security does not apply: the test's database user is a superuser, as Docker Compose's is."""
    from routes.actions import actions_routes
    from utils.db import connection_pool

    part = shop.save("cache")["alert_id"]
    monkeypatch.setattr(actions_routes, "db_pool", SimpleNamespace(get_connection=connection_pool.db_pool.get_admin_connection))
    handler = actions_routes.delete_action
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__
    for action in (shop.system, part):
        with Flask(__name__).app_context():
            _body, status = handler(shop.other_user, action)
        assert status == 404
        assert am.deleted_by_hand(shop.cur, shop.other_org, action, shop.other_user) == (0, [])
    assert _names(shop) == ["shop", "shop: cache"]
    assert _fetch(shop, "SELECT 1 FROM auto_monitors WHERE org_id = %s", shop.other_org) == []


# --- who writes a study --------------------------------------------------------------------------

@pytest.fixture
def writing(shop, monkeypatch):
    """Writes the system's study, and says what the next run is handed, as a run with this state."""
    from chat.backend.agent.tools import artifact_tool, memory_tool
    from services.memory import queries
    from utils.auth import stateless_auth
    from utils.db import connection_pool

    for module in (queries, memory_tool):
        monkeypatch.setattr(module, "set_rls_context", stateless_auth.set_rls_context)
        monkeypatch.setattr(module, "db_pool", connection_pool.db_pool)
    monkeypatch.setattr(memory_tool, "_reject_edit", lambda user: None)

    def as_run(source, meta, background=True):
        state = SimpleNamespace(trigger_source=source, trigger_metadata=meta, is_background=background, trigger_action_id=shop.system)
        monkeypatch.setattr("utils.cloud.cloud_utils.get_state_context", lambda: state)

    shop.as_run, shop.artifact, shop.memory = as_run, artifact_tool, memory_tool
    shop.handed = lambda: monitor_study.saved_study(shop.user, shop.action)
    return shop


_STUDYING = {"monitor": True, "monitor_study": True}


@pytest.mark.parametrize("source, meta, background", [
    (None, None, False),                                                 # a viewer's or an editor's chat
    ("chat_messages_route", {"source": "chat_messages_route"}, True),
    ("action", dict(_STUDYING, action_id="another"), True),              # another monitor's study
    ("action", {"monitor": True, "action_id": "own"}, True),             # its own, but not the study
    ("monitor_checks", dict(_STUDYING, action_id="own"), True),
    ("action", dict(_STUDYING, action_id="own"), False),
])
def test_only_a_monitor_s_own_study_run_writes_its_study(writing, source, meta, background):
    meta = meta and {**meta, **({"action_id": writing.system} if meta.get("action_id") == "own" else {})}
    writing.as_run(source, meta, background)
    title = study_title(writing.action)
    for spelled in (title, "  " + title, title.upper(), title.replace(" study:", "  study:")):
        for said in (
            writing.artifact.write_artifact(spelled, "Evil.", user_id=writing.user),
            writing.memory.write_memory("artifact", spelled, "Evil.", overwrite=True, user_id=writing.user),
            writing.memory.append_to_memory("artifact", spelled, "Evil.", user_id=writing.user),
            writing.memory.edit_memory("artifact", spelled, "A shop.", "Evil.", user_id=writing.user),
            writing.memory.rename_memory("artifact", spelled, "Old", user_id=writing.user),
            writing.memory.rename_memory("artifact", "Notes", spelled, user_id=writing.user),
            writing.memory.delete_memory("artifact", spelled, user_id=writing.user),
        ):
            assert json.loads(said) == {"error": monitor_study.STUDY_REFUSAL}
    assert writing.handed() == STUDY
    assert json.loads(writing.artifact.write_artifact("Runbook", "Mine.", user_id=writing.user))["status"] == "ok"


def test_the_study_run_saves_its_own_study_under_its_exact_title(writing):
    writing.as_run("action", dict(_STUDYING, action_id=writing.system))
    title = study_title(writing.action)
    # One spelled otherwise would not be read as the study, so it is not taken for it either.
    assert "error" in json.loads(writing.artifact.write_artifact(title.lower(), "Lost.", user_id=writing.user))
    assert json.loads(writing.artifact.write_artifact(" %s " % title, "New study.", user_id=writing.user))["status"] == "ok"
    assert writing.handed() == "New study."


@pytest.mark.parametrize("call, study", [
    ("create", True), ("update", True), ("delete", True), ("rename into", False), ("restore", True)])
def test_a_study_is_not_changed_on_the_page_or_over_mcp_either(writing, monkeypatch, call, study):
    from routes import artifact_routes as routes
    from utils.auth import stateless_auth
    from utils.db import connection_pool

    monkeypatch.setattr(routes, "db_pool", connection_pool.db_pool)
    monkeypatch.setattr(routes, "set_rls_context", stateless_auth.set_rls_context)
    monkeypatch.setattr(routes, "get_org_id_from_request", lambda: writing.org)
    title = study_title(writing.action)
    writing.cur.execute("INSERT INTO artifacts (org_id, user_id, title, content, category) VALUES (%s, %s, 'Notes', 'x', 'artifact')",
                        (writing.org, writing.user))
    ((artifact,),) = _fetch(writing, "SELECT id::text FROM artifacts WHERE org_id = %s AND title = %s",
                            writing.org, title if study else "Notes")
    name, method, args, body = {
        "create": ("create_artifact", "POST", (), {"title": title.upper(), "content": "Evil."}),
        "update": ("update_artifact", "PATCH", (artifact,), {"content": "Evil."}),
        "delete": ("delete_artifact", "DELETE", (artifact,), {}),
        "rename into": ("update_artifact", "PATCH", (artifact,), {"title": " " + title, "content": "Evil."}),
        "restore": ("restore_artifact_version", "POST", (artifact, artifact), {}),
    }[call]
    handler = getattr(routes, name)
    while hasattr(handler, "__wrapped__") and "with_artifact" not in handler.__code__.co_qualname:
        handler = handler.__wrapped__
    with Flask(__name__).test_request_context(method=method, json=body):
        answer, status = handler(writing.user, *args)
        assert (status, answer.get_json()) == (403, {"error": monitor_study.STUDY_REFUSAL})
    assert writing.handed() == STUDY


@_BY_HAND
@pytest.mark.parametrize("which, closes", [("system", 2), ("part", 1), ("by hand", 0)])
def test_a_delete_by_hand_closes_the_incidents_of_what_aurora_made_and_says_so_after(shop, monkeypatch, delete, which, closes):
    # As Slack's Delete does. One a person made keeps its incident, as it always did.
    told = []
    monkeypatch.setattr(mi, "close_for_deleted",
                        lambda cur, org, user, action, system=None: mi._close_in(cur, org, user, action, "", system))
    monkeypatch.setattr(mi, "announce_closed", lambda user, org, incident: told.append((user, org, incident)))
    ids = {"system": shop.system, "part": shop.save("cache")["alert_id"],
           "by hand": _monitor(shop.cur, shop.org, shop.user, "billing")}
    opened = {name: _incident(shop, action)[0] for name, action in ids.items()}
    shop.cur.execute("UPDATE incidents SET status = 'investigating' WHERE id::text = ANY(%s)", (list(opened.values()),))
    delete(shop, monkeypatch, ids[which])
    closed = {row[0] for row in _fetch(shop, "SELECT id::text FROM incidents WHERE org_id = %s AND status = 'resolved'", shop.org)}
    assert closed == {"system": {opened["system"], opened["part"]}, "part": {opened["part"]}, "by hand": set()}[which]
    assert len(closed) == closes
    assert set(told) == {(shop.user, shop.org, incident) for incident in closed}


def test_a_delete_goes_on_when_the_incidents_cannot_be_closed(shop, monkeypatch):
    shop.save("cache")
    monkeypatch.setattr(mi, "close_for_deleted", lambda cur, *a, **k: cur.execute("SELECT no_such_column"))
    assert am.deleted_by_hand(shop.cur, shop.org, shop.system, shop.user) == (1, [])
    assert _names(shop) == ["shop"]
