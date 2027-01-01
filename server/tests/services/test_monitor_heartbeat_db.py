"""The heartbeat against Postgres: which monitors are due, and what one heartbeat does (DEV-1880, step 2).

Every test runs in one transaction that is rolled back. The commands themselves
are not run: judge is replaced, so these tests are about the rows.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from services.actions import monitor_checks as mc
from services.actions import monitor_fixer
from services.actions import monitor_heartbeat as hb
from services.actions import monitor_wake
from services.detection import STATUS_ERROR, STATUS_FAIL, STATUS_PASS
from services.detection.assertion import Verdict
from tests.services.test_monitor_checks_db import (  # noqa: F401  (fixtures)
    _CHECK, _PROBE_ROLE, _checks_on, _monitor, _new_sentence, db,
)


def _ready(d, checks=None, action=None, org=None):
    """Give a monitor a ready row, as a writer's save leaves it."""
    action, org = action or d.action, org or d.a_org
    d.state["org"] = org
    d.cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    d.cur.execute("SELECT instructions FROM actions WHERE id = %s", (action,))
    mark = mc.study_mark({"id": action, "instructions": d.cur.fetchone()[0]})
    assert mc._claim(d.cur, org, action, mark)
    owner = d.a_user if org == d.a_org else d.b_user
    assert mc.save(owner, action, mark, checks or [_CHECK, dict(_CHECK, name="web")])
    d.state["org"] = d.a_org
    return mark


def _row(d, action=None):
    d.cur.execute("SET LOCAL myapp.current_org_id = %s", (d.a_org,))
    d.cur.execute("SELECT seen, beat_at FROM monitor_checks WHERE action_id = %s", (action or d.action,))
    row = d.cur.fetchone()
    return None if row is None else dict(zip(("seen", "beat_at"), row))


def _beat_was(d, minutes):
    d.cur.execute("UPDATE monitor_checks SET beat_at = NOW() - %s * INTERVAL '1 minute'", (minutes,))


def _due(d, org=None, limit=50):
    org = org or d.a_org
    d.cur.execute("SET LOCAL myapp.current_org_id = %s", (org,))
    return [a for a, _owner in hb.claim_due(d.cur, org, 900, limit)]


# --- which monitors are due ------------------------------------------------------------------------

def test_a_monitor_with_checks_is_due_at_once_then_again_after_15_minutes(db):
    _ready(db)
    assert _due(db) == [db.action]
    assert _due(db) == []
    _beat_was(db, 14)
    assert _due(db) == []
    _beat_was(db, 16)
    assert _due(db) == [db.action]


@pytest.mark.parametrize("change", [
    "UPDATE monitor_checks SET state = 'writing'",
    "UPDATE monitor_checks SET state = 'none'",
    "UPDATE actions SET enabled = false",
    "UPDATE actions SET trigger_config = '{\"interval_seconds\": 3600}'",
])
def test_a_monitor_that_is_off_or_has_no_ready_checks_is_never_due(db, change):
    _ready(db)
    db.cur.execute(change)
    assert _due(db) == []


def test_an_org_claims_only_its_own_monitors_even_without_row_security(db):
    other = _monitor(db.cur, db.b_org, db.b_user, "Tell me if the queue backs up")
    _ready(db, action=other, org=db.b_org)
    _ready(db)
    assert _due(db) == [db.action]
    assert _due(db, org=db.b_org) == [other]


def test_at_most_the_limit_per_tick_and_the_rest_stay_due(db):
    second = _monitor(db.cur, db.a_org, db.a_user, "Tell me if payments stop")
    _ready(db)
    _ready(db, action=second)
    assert len(_due(db, limit=1)) == 1
    assert len(_due(db, limit=1)) == 1
    assert _due(db) == []


def test_the_tick_queues_one_heartbeat_per_due_monitor_as_its_owner(db, monkeypatch):
    _ready(db)
    queued = []
    monkeypatch.setattr(hb, "_org_representatives", lambda: [(db.a_user, db.a_org), (db.b_user, db.b_org)])
    monkeypatch.setattr(hb, "db_pool", _pool(db))
    monkeypatch.setattr(hb, "set_rls_context", _rls(db))
    monkeypatch.setattr(hb, "beat", SimpleNamespace(delay=lambda *args: queued.append(args)))
    assert hb.queue_due() == 1
    assert queued == [(db.action, db.a_org, db.a_user)]
    assert hb.queue_due() == 0


def test_another_org_cannot_claim_a_monitor_under_row_security(db):
    _ready(db)
    db.cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (_PROBE_ROLE,))
    if not db.cur.fetchone():
        db.cur.execute("CREATE ROLE %s NOLOGIN NOSUPERUSER NOBYPASSRLS" % _PROBE_ROLE)
    db.cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON monitor_checks TO %s" % _PROBE_ROLE)
    db.cur.execute("GRANT SELECT ON actions TO %s" % _PROBE_ROLE)
    db.cur.execute("SET LOCAL ROLE %s" % _PROBE_ROLE)
    db.cur.execute("SET LOCAL myapp.current_org_id = %s", (db.b_org,))
    # Asked as org B but naming org A: row security still hides A's rows.
    assert hb.claim_due(db.cur, db.a_org, 900, 50) == []
    db.cur.execute("RESET ROLE")
    assert _row(db)["beat_at"] is None


# --- one heartbeat -------------------------------------------------------------------------------

def _pool(d):
    @contextmanager
    def connection():
        yield SimpleNamespace(cursor=lambda: _Cursor(d.cur), commit=lambda: None)
    return SimpleNamespace(get_admin_connection=connection)


class _Cursor:
    def __init__(self, cur):
        self.cur = cur

    def __enter__(self):
        return self.cur

    def __exit__(self, *exc):
        return False


def _rls(d):
    def set_rls(cur, conn, user_id, org_id=None, log_prefix=""):
        cur.execute("SET LOCAL myapp.current_org_id = %s", (org_id,))
        return True
    return set_rls


@pytest.fixture
def heart(db, monkeypatch):
    from services.detection import execution

    h = SimpleNamespace(db=db, judged=[], released=[], verdicts={}, started=[], room=True, spare=True,
                        incident=False, start_fails=False, fixers=[], fixer_fails=False, told=[], back=[],
                        slack=True, looks=[])
    monkeypatch.setattr(hb, "db_pool", _pool(db))
    monkeypatch.setattr(hb, "set_rls_context", _rls(db))
    monkeypatch.setattr(monitor_wake, "_has_room", lambda user_id, keep=0: h.room and (keep == 0 or h.spare))
    monkeypatch.setattr(monitor_wake, "incident_is_open", lambda user_id, action_id: h.incident)

    def start(action_id, user_id, decision):
        if h.start_fails:
            return ""
        h.started.append((action_id, user_id, decision.trigger_context()))
        return "run-%d" % len(h.started)

    monkeypatch.setattr(monitor_wake, "start", start)

    def judge(check, user_id, check_id, at=None, timeout=None, keep_pod=False):
        h.judged.append((check["name"], user_id, check_id, timeout, keep_pod))
        answer = h.verdicts.get(check["name"], Verdict(STATUS_PASS, observed="2"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(execution, "judge", judge)
    monkeypatch.setattr(execution, "release_pod", lambda user_id, check_id: h.released.append(check_id))

    def start_run(user_id, org_id, action, title, prompt, meta):
        """The fixer's run: kept in h.fixers in place of a background chat."""
        if h.fixer_fails:
            return ""
        h.fixers.append(SimpleNamespace(user=user_id, prompt=prompt, **meta))
        return "fixer-%d" % len(h.fixers)

    monkeypatch.setattr(mc, "start_run", start_run)

    def tell_installer(user_id, provider, checks, detail):
        h.told.append((provider, checks, detail))
        return "U1" if h.slack else None

    monkeypatch.setattr(hb.access, "tell_installer", tell_installer)
    resolve = hb.access.resolve
    monkeypatch.setattr(hb.access, "resolve", lambda cur, org, provider: (h.back.append(provider), resolve(cur, org, provider)))

    from services.actions import executor

    def dispatch_action(action_id, user_id, trigger_context):
        h.looks.append((action_id, user_id, trigger_context))
        return "look-%d" % len(h.looks)

    monkeypatch.setattr(executor, "dispatch_action", dispatch_action)
    return h


def _beat(h):
    return hb.run_heartbeat(h.db.action, h.db.a_org, h.db.a_user)


def test_a_heartbeat_runs_every_check_in_order_in_one_pod_given_back_once(heart):
    _ready(heart.db)
    answers = _beat(heart)
    pod = "monitor-beat-%s" % heart.db.action
    assert heart.judged == [("orders", heart.db.a_user, pod, 15, True), ("web", heart.db.a_user, pod, 15, True)]
    assert heart.released == [pod]
    assert [(a["name"], a["status"]) for a in answers] == [("orders", "pass"), ("web", "pass")]


def test_a_heartbeat_does_not_run_a_monitor_whose_owner_moved_to_another_org(heart):
    _ready(heart.db)
    heart.db.cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (heart.db.b_org, heart.db.a_user))
    assert _beat(heart) == []
    assert heart.judged == []


def test_what_a_check_read_is_redacted_before_it_reaches_the_run(heart, monkeypatch):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="raw reading", detail="saw raw reading")}
    monkeypatch.setattr(hb, "redact_tool_output",
                        lambda tool, text, user_id, session_id: text.replace("raw", "[hidden]"))
    answers = _beat(heart)
    assert "raw" not in str(answers)
    assert heart.started[0][2]["read"] == {"web": "[hidden] reading"}


def test_off_and_could_not_run_are_told_apart(heart):
    _ready(heart.db, [_CHECK, dict(_CHECK, name="web"), dict(_CHECK, name="queue")])
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0", detail="0 gte 1 is false"),
                      "queue": Verdict(STATUS_ERROR, detail="NotFound", ran=True)}
    answers = {a["name"]: a for a in _beat(heart)}
    assert answers["orders"]["status"] == STATUS_PASS
    assert (answers["web"]["status"], answers["web"]["observed"]) == (STATUS_FAIL, "0")
    assert (answers["queue"]["status"], answers["queue"]["detail"]) == (STATUS_ERROR, "NotFound")


def test_a_check_that_raises_is_could_not_run_and_the_rest_still_run(heart):
    _ready(heart.db)
    heart.verdicts = {"orders": RuntimeError("boom")}
    answers = _beat(heart)
    assert [(a["name"], a["status"]) for a in answers] == [("orders", STATUS_ERROR), ("web", STATUS_PASS)]
    assert heart.released == ["monitor-beat-%s" % heart.db.action]


def test_a_check_that_reads_healthy_is_no_longer_seen_and_one_still_off_stays_seen(heart):
    _ready(heart.db)
    heart.db.cur.execute("UPDATE monitor_checks SET seen = '[\"orders\", \"web\", \"gone\"]'")
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(heart)
    # A check no longer in the list is forgotten too.
    assert _row(heart.db)["seen"] == ["web"]


def test_an_edited_sentence_drops_the_old_checks_and_runs_none(heart):
    _ready(heart.db)
    _new_sentence(heart.db)
    assert _beat(heart) == []
    assert heart.judged == []
    assert _row(heart.db) is None


@pytest.mark.parametrize("change", [
    "UPDATE actions SET enabled = false",
    "UPDATE actions SET trigger_config = '{\"interval_seconds\": 3600}'",
    "UPDATE monitor_checks SET state = 'writing'",
    "DELETE FROM actions",
])
def test_a_heartbeat_queued_before_the_monitor_changed_runs_nothing(heart, change):
    _ready(heart.db)
    heart.db.cur.execute(change + " WHERE " + ("id" if "actions" in change else "action_id") + " = %s",
                         (heart.db.action,))
    assert _beat(heart) == []
    assert heart.judged == []


def test_a_heartbeat_queued_before_the_switch_went_off_runs_nothing(heart, monkeypatch):
    _ready(heart.db)
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert _beat(heart) == []
    assert heart.judged == []


# --- the wake (step 3) ---------------------------------------------------------------------------

def _run(d, source="schedule", status="success", hours_ago=0):
    d.cur.execute(
        """INSERT INTO action_runs (action_id, org_id, user_id, status, trigger_context, started_at)
           VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP - %s * INTERVAL '1 hour')""",
        (d.action, d.a_org, d.a_user, status, '{"source": "%s"}' % source, hours_ago),
    )


def test_a_check_going_off_starts_the_monitors_run_as_its_owner_and_is_then_seen(heart):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(heart)
    action, owner, context = heart.started[0]
    assert (action, owner) == (heart.db.action, heart.db.a_user)
    assert {k: context[k] for k in ("source", "off", "lost")} == {"source": "checks", "off": ["web"], "lost": []}
    # When the list it ran was saved, so the run's strikes go to that list only.
    assert context["saved"] == _saved_at(heart.db)
    assert _row(heart.db)["seen"] == ["web"]
    # Still off on the next heartbeat: no second run.
    _beat(heart)
    assert len(heart.started) == 1


@pytest.mark.parametrize("blocked", [
    "a run is going", "a run is waiting", "six runs today", "no room", "start failed",
])
def test_a_run_that_cannot_start_leaves_seen_as_it_was_so_the_next_heartbeat_tries_again(heart, blocked):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    if blocked == "a run is going":
        _run(heart.db, status="running")
    elif blocked == "a run is waiting":
        _run(heart.db, status="pending")
    elif blocked == "six runs today":
        for _ in range(6):
            _run(heart.db, source="checks")
    elif blocked == "no room":
        heart.room = False
    else:
        heart.start_fails = True
    _beat(heart)
    assert _row(heart.db)["seen"] == []
    if blocked != "start failed":
        assert heart.started == []


def test_only_runs_checks_started_in_the_last_day_count_toward_six(heart):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    for _ in range(5):
        _run(heart.db, source="checks")
    _run(heart.db, source="checks", hours_ago=25)
    for _ in range(3):
        _run(heart.db, source="schedule")
    _beat(heart)
    assert len(heart.started) == 1


def test_recovery_runs_do_not_use_up_the_runs_a_failure_needs(heart):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    for _ in range(6):
        heart.db.cur.execute(
            "INSERT INTO action_runs (action_id, org_id, user_id, status, trigger_context) VALUES (%s, %s, %s, %s, %s)",
            (heart.db.action, heart.db.a_org, heart.db.a_user, "success", '{"source": "checks", "recovered": ["web"]}'),
        )
    assert "6 recovery runs" in monitor_wake.why_not(
        heart.db.cur, heart.db.a_org, heart.db.action, heart.db.a_user, monitor_wake.RECOVERED)
    _beat(heart)
    assert len(heart.started) == 1


def test_a_check_that_went_off_reading_healthy_with_the_incident_open_starts_one_run(heart):
    _ready(heart.db)
    heart.db.cur.execute("UPDATE monitor_checks SET seen = '[\"web\"]'")
    heart.incident = True
    _beat(heart)
    assert heart.started == [(heart.db.action, heart.db.a_user, {"source": "checks", "recovered": ["web"]})]
    assert _row(heart.db)["seen"] == []
    _beat(heart)
    assert len(heart.started) == 1


def test_a_recovery_that_cannot_start_is_asked_for_again_on_the_next_heartbeat(heart):
    _ready(heart.db)
    heart.db.cur.execute("UPDATE monitor_checks SET seen = '[\"web\"]'")
    heart.incident, heart.room = True, False
    _beat(heart)
    assert heart.started == []
    assert _row(heart.db)["seen"] == ["web"]
    heart.room = True
    _beat(heart)
    assert heart.started[0][2] == {"source": "checks", "recovered": ["web"]}


def test_a_recovery_waits_while_the_owner_is_past_half_the_cap_and_a_failure_does_not(heart):
    # A failure that wakes many monitors needs the slots; a recovery only confirms the end of one.
    _ready(heart.db)
    heart.db.cur.execute("UPDATE monitor_checks SET seen = '[\"web\"]'")
    heart.incident, heart.spare = True, False
    _beat(heart)
    assert heart.started == []
    assert _row(heart.db)["seen"] == ["web"]
    heart.spare = True
    _beat(heart)
    assert heart.started[0][2] == {"source": "checks", "recovered": ["web"]}


def test_a_check_that_goes_off_starts_its_run_while_the_owner_is_past_half_the_cap(heart):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    heart.spare = False
    _beat(heart)
    assert len(heart.started) == 1
    assert heart.started[0][2]["off"] == ["web"]


def test_a_list_the_writer_saved_while_the_checks_ran_is_not_given_the_old_seen(heart, monkeypatch):
    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    real_start = monitor_wake.start

    def save_meanwhile(action_id, user_id, decision):
        heart.db.cur.execute("UPDATE monitor_checks SET seen = '[]', updated_at = clock_timestamp()")
        return real_start(action_id, user_id, decision)

    monkeypatch.setattr(monitor_wake, "start", save_meanwhile)
    _beat(heart)
    assert heart.started
    assert _row(heart.db)["seen"] == []


def test_a_saved_check_that_writes_is_refused_when_it_runs_and_nothing_is_executed(db, monkeypatch):
    # The wall's third rule, with the real judge: a row changed behind the writer cannot run a write.
    from services.detection import execution

    monkeypatch.setattr(execution, "_execute", lambda *a, **k: pytest.fail("a write was executed"))
    verdict = execution.judge(dict(_CHECK, command="delete pod web-1 -n shop"), db.a_user, "monitor-beat-x")
    assert verdict.status == STATUS_ERROR
    assert "not read-only" in verdict.detail


# --- strikes (step 4) ----------------------------------------------------------------------------

def _saved_at(d):
    d.cur.execute("SELECT updated_at FROM monitor_checks WHERE action_id = %s", (d.action,))
    return d.cur.fetchone()[0].isoformat()


@pytest.fixture
def strikes(heart, monkeypatch):
    """after_run as the task calls it, on the run the heartbeat started."""
    import json
    import uuid
    d = heart.db
    orgs = {d.a_user: d.a_org, d.b_user: d.b_org}

    def set_rls(cur, conn, user_id, org_id=None, log_prefix=""):
        cur.execute("SET LOCAL myapp.current_org_id = %s", (orgs[user_id],))
        return orgs[user_id]

    monkeypatch.setattr(monitor_wake, "db_pool", _pool(d))
    monkeypatch.setattr(monitor_wake, "set_rls_context", set_rls)
    def ended(context, said, user=None, failed=False):
        """A run with this trigger context ended with *said* as its last message. after_run's answer."""
        session, run = "s-" + uuid.uuid4().hex[:12], str(uuid.uuid4())
        d.cur.execute("SET LOCAL myapp.current_org_id = %s", (d.a_org,))
        d.cur.execute(
            "INSERT INTO chat_sessions (id, user_id, org_id, title, messages) VALUES (%s, %s, %s, 't', %s)",
            (session, d.a_user, d.a_org, json.dumps([{"sender": "user", "text": "look"},
                                                     {"sender": "bot", "text": said}])),
        )
        d.cur.execute(
            """INSERT INTO action_runs (id, action_id, org_id, user_id, status, trigger_context, chat_session_id)
               VALUES (%s, %s, %s, %s, 'success', %s, %s)""",
            (run, d.action, d.a_org, d.a_user, json.dumps(context), session),
        )
        return monitor_wake.after_run(user or d.a_user, d.action, run, failed=failed)

    def off_then(said, **kwargs):
        """One heartbeat with web off, then the run it started ends with *said*."""
        heart.db.cur.execute("UPDATE monitor_checks SET seen = '[]'")
        heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
        before = len(heart.started)
        _beat(heart)
        if len(heart.started) == before:
            return "no run"
        return ended(heart.started[-1][2], said, **kwargs)

    heart.ended, heart.off_then = ended, off_then
    return heart


_OK = "Orders are flowing.\nVERDICT: OK orders were placed in the last ten minutes."
_PROBLEM = "VERDICT: PROBLEM no orders for twenty minutes."
_UNSURE = "VERDICT: UNSURE the orders table could not be read."


def _strikes(d):
    d.cur.execute("SELECT strikes FROM monitor_checks WHERE action_id = %s", (d.action,))
    return d.cur.fetchone()[0]


def test_two_runs_started_for_nothing_pause_the_check_and_it_starts_no_third(strikes):
    _ready(strikes.db)
    assert strikes.off_then(_OK) == {"web": 1}
    assert strikes.off_then(_OK) == {"web": 2}
    assert strikes.off_then(_OK) == "no run"
    assert len(strikes.started) == 2
    # Paused, not removed: it still runs and is counted.
    assert ("web", strikes.db.a_user) in [(n, u) for n, u, *_ in strikes.judged[-2:]]


def test_a_paused_check_does_not_hide_another_that_goes_off(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"web\": 2}'")
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0"), "orders": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    assert strikes.started[0][2]["off"] == ["orders"]


@pytest.mark.parametrize("said", [_PROBLEM, _UNSURE])
def test_a_problem_or_unsure_clears_the_strike(strikes, said):
    _ready(strikes.db)
    assert strikes.off_then(_OK) == {"web": 1}
    assert strikes.off_then(said) == {}
    assert strikes.off_then(_OK) == {"web": 1}


def test_a_run_with_no_verdict_line_changes_nothing(strikes):
    _ready(strikes.db)
    assert strikes.off_then(_OK) == {"web": 1}
    assert strikes.off_then("I looked around.") == {"web": 1}


# --- checks that cannot run ----------------------------------------------------------------------

def _state(d):
    d.cur.execute("SELECT errors, to_fix, lost, strikes, seen, look_again FROM monitor_checks WHERE action_id = %s",
                  (d.action,))
    return SimpleNamespace(**dict(zip(("errors", "to_fix", "lost", "strikes", "seen", "look_again"), d.cur.fetchone())))


_NOT_FOUND = Verdict(STATUS_ERROR, detail='deployments.apps "web" not found', ran=True)
_FORBIDDEN = Verdict(STATUS_ERROR, detail="Forbidden", ran=False)


def test_the_first_time_a_check_cannot_run_nothing_happens(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"web": _NOT_FOUND}
    _beat(strikes)
    assert (strikes.started, strikes.fixers, strikes.told) == ([], [], [])
    state = _state(strikes.db)
    assert (state.errors, state.to_fix, state.strikes, state.seen) == ({"web": 1}, {}, {}, [])
    # It runs again: the count starts over, so two drops that are not in a row do nothing either.
    strikes.verdicts = {}
    _beat(strikes)
    assert _state(strikes.db).errors == {}


def test_twice_in_a_row_it_starts_one_run_and_that_runs_ok_sends_it_to_the_fixer(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"web": _NOT_FOUND}
    _beat(strikes)
    assert strikes.started == []
    _beat(strikes)
    (_action, _owner, context), = strikes.started
    assert (context["off"], context["lost"]) == (["web"], [])
    # What it reads may be gone, so no fixer touches it before the run has looked, and one run is enough.
    _beat(strikes)
    assert (len(strikes.started), strikes.fixers, _state(strikes.db).to_fix) == (1, [], {})
    assert strikes.ended(context, _OK) == {"web": 1}
    fixer, = strikes.fixers
    assert (fixer.names, fixer.off, fixer.study_mark) == (["web"], ["web"], strikes.db.old)
    assert '<<CHECK_READ>>\ndeployments.apps "web" not found\n' in fixer.prompt


@pytest.mark.parametrize("said", [_PROBLEM, _UNSURE])
def test_a_check_that_cannot_run_goes_to_no_fixer_when_its_run_does_not_say_ok(strikes, said):
    _ready(strikes.db)
    strikes.verdicts = {"web": _NOT_FOUND}
    _beat(strikes)
    _beat(strikes)
    assert strikes.ended(strikes.started[-1][2], said) == {}
    _beat(strikes)
    assert (len(strikes.started), strikes.fixers) == (1, [])


def test_a_fixer_that_cannot_start_is_tried_again_on_a_later_heartbeat(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"web": _NOT_FOUND}
    strikes.spare = False
    _beat(strikes)
    _beat(strikes)
    strikes.ended(strikes.started[-1][2], _OK)
    assert strikes.fixers == []
    assert _state(strikes.db).to_fix["web"]["read"] == 'deployments.apps "web" not found'
    strikes.spare = True
    _beat(strikes)
    assert [f.names for f in strikes.fixers] == [["web"]]


def test_every_check_of_a_connection_unreached_twice_starts_one_run_and_tells_the_installer_once(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"orders": _FORBIDDEN, "web": _FORBIDDEN}
    _beat(strikes)
    assert (strikes.started, strikes.told) == ([], [])
    _beat(strikes)
    (_action, owner, context), = strikes.started
    assert (owner, context["off"], context["lost"]) == (strikes.db.a_user, [], ["onprem_kubectl c1"])
    assert strikes.told == [("onprem_kubectl", 2, "Forbidden")]
    assert _state(strikes.db).lost == ["onprem_kubectl c1"]
    # Still lost: no second run, no second message, and nothing for the fixer, which could not reach it either.
    _beat(strikes)
    _beat(strikes)
    assert (len(strikes.started), len(strikes.told), strikes.fixers) == (1, 1, [])
    # That run's OK gives nobody a strike.
    assert strikes.ended(context, _OK) == {}
    # One of its checks runs again: the connection is back, and its checks count again.
    strikes.verdicts = {"web": _FORBIDDEN}
    _beat(strikes)
    state = _state(strikes.db)
    assert (state.lost, strikes.back) == ([], [monitor_wake.notice_key("onprem_kubectl c1")])
    # Kept apart from the older checks' notice for the same provider.
    strikes.db.cur.execute("SELECT provider FROM detection_access_alerts WHERE org_id = %s", (strikes.db.a_org,))
    assert [row[0] for row in strikes.db.cur.fetchall()] == [monitor_wake.notice_key("onprem_kubectl c1")]
    # The one that still cannot run is a broken check now: the monitor's run looks at it.
    assert (strikes.started[-1][2]["off"], len(strikes.started), strikes.fixers) == (["web"], 2, [])


def test_a_run_for_a_lost_connection_that_cannot_start_is_tried_again(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"orders": _FORBIDDEN, "web": _FORBIDDEN}
    strikes.room = False
    _beat(strikes)
    _beat(strikes)
    assert (strikes.started, _state(strikes.db).lost) == ([], [])
    strikes.room = True
    _beat(strikes)
    assert strikes.started[0][2]["lost"] == ["onprem_kubectl c1"]
    assert _state(strikes.db).lost == ["onprem_kubectl c1"]


def test_a_notice_that_did_not_go_out_is_sent_by_a_later_heartbeat(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"orders": _FORBIDDEN, "web": _FORBIDDEN}
    strikes.slack = False
    _beat(strikes)
    _beat(strikes)
    assert len(strikes.told) == 1
    strikes.slack = True
    _beat(strikes)
    _beat(strikes)
    assert len(strikes.told) == 2  # the one that failed, the one that went out, and then no more


def test_a_check_on_a_closed_laptop_is_skipped_and_counts_for_nothing(strikes):
    laptop = dict(_CHECK, name="web", provider="laptop", target="", command="kubectl get pods -n shop")
    _ready(strikes.db, [_CHECK, laptop])
    strikes.db.cur.execute("UPDATE monitor_checks SET seen = '[\"web\"]'")
    strikes.verdicts = {"web": Verdict(STATUS_ERROR, detail="no laptop is online right now", ran=False, offline=True)}
    for _ in range(3):
        answers = _beat(strikes)
    assert [a["status"] for a in answers] == [STATUS_PASS, monitor_wake.SKIPPED]
    state = _state(strikes.db)
    # Not could-not-run, not lost, and not healthy either: it stays seen.
    assert (state.errors, state.lost, state.to_fix, state.seen) == ({}, [], {}, ["web"])
    assert (strikes.started, strikes.fixers, strikes.told) == ([], [], [])


def test_recovery_and_scheduled_runs_give_no_strikes(strikes):
    _ready(strikes.db)
    assert strikes.ended({"source": "checks", "recovered": ["web"]}, _OK) is None
    assert strikes.ended({"source": "schedule"}, _OK) is None
    assert strikes.ended({}, _OK) is None
    assert _strikes(strikes.db) == {}


def test_checks_written_again_while_the_run_went_get_none_of_its_strikes(strikes, monkeypatch):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    strikes.db.cur.execute("UPDATE monitor_checks SET updated_at = clock_timestamp()")
    assert strikes.ended(strikes.started[0][2], _OK) is None
    assert _strikes(strikes.db) == {}


def test_a_new_list_starts_with_no_strikes(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"web\": 2}'")
    strikes.db.cur.execute("UPDATE monitor_checks SET state = 'writing'")
    mark = mc.study_mark({"id": strikes.db.action, "instructions": "Tell me if orders stop"})
    assert mc.save(strikes.db.a_user, strikes.db.action, mark, [_CHECK, dict(_CHECK, name="web")])
    assert _strikes(strikes.db) == {}


def test_strikes_forget_checks_no_longer_in_the_list(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"gone\": 1, \"orders\": 1}'")
    assert strikes.off_then(_OK) == {"orders": 1, "web": 1}
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"gone\": 1}'")
    assert strikes.off_then(_OK) == {"web": 1}


def test_another_orgs_user_cannot_strike_a_check(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    assert strikes.ended(strikes.started[0][2], _OK, user=strikes.db.b_user) is None
    assert _strikes(strikes.db) == {}


def test_with_the_switch_off_no_strikes_are_counted(strikes, monkeypatch):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert strikes.ended(strikes.started[0][2], _OK) is None


# --- the fixer (step 4) --------------------------------------------------------------------------

def _fixing(d):
    d.cur.execute("SELECT fixing, jsonb_array_length(fixes) FROM monitor_checks WHERE action_id = %s", (d.action,))
    return d.cur.fetchone()


def _commands(d):
    d.cur.execute("SELECT state, commands, strikes, seen, updated_at FROM monitor_checks WHERE action_id = %s",
                  (d.action,))
    state, commands, strikes, seen, updated_at = d.cur.fetchone()
    return SimpleNamespace(state=state, commands={c["name"]: c for c in commands}, strikes=strikes, seen=seen,
                           saved=updated_at.isoformat())


def test_an_ok_starts_a_fixer_for_the_check_with_what_it_read_and_the_verdict(strikes):
    _ready(strikes.db)
    strikes.off_then(_OK)
    fixer, = strikes.fixers
    assert (fixer.user, fixer.study_mark, fixer.names, fixer.off) == (strikes.db.a_user, strikes.db.old, ["web"], ["web"])
    assert "<<CHECK_READ>>\n0\n<<END_CHECK_READ>>" in fixer.prompt
    assert "<<RUN_VERDICT>>\nVERDICT: OK orders were placed in the last ten minutes.\n<<END_RUN_VERDICT>>" in fixer.prompt
    assert _fixing(strikes.db) == (fixer.fix, 1)
    # It has them now: nothing waits.
    assert _state(strikes.db).to_fix == {}


def test_every_check_that_was_off_goes_to_the_same_fixer_run(strikes):
    _ready(strikes.db, [_CHECK, dict(_CHECK, name="web"), dict(_CHECK, name="queue")])
    strikes.verdicts = {name: Verdict(STATUS_FAIL, observed="0") for name in ("orders", "web", "queue")}
    _beat(strikes)
    assert strikes.ended(strikes.started[-1][2], _OK) == {"orders": 1, "web": 1, "queue": 1}
    fixer, = strikes.fixers
    assert fixer.names == ["orders", "web", "queue"]
    assert [fixer.prompt.count("Check %d\n" % n) for n in (1, 2, 3, 4)] == [1, 1, 1, 0]


def test_a_check_that_was_off_and_one_that_cannot_run_share_a_run_and_a_fixer(strikes):
    _ready(strikes.db, [_CHECK, dict(_CHECK, name="web"), dict(_CHECK, name="queue")])
    strikes.verdicts = {"queue": _NOT_FOUND}
    _beat(strikes)
    strikes.verdicts = {"queue": _NOT_FOUND, "web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    (_action, _owner, context), = strikes.started
    assert context["off"] == ["web", "queue"]
    strikes.ended(context, _OK)
    fixer, = strikes.fixers
    assert (fixer.names, fixer.off) == (["web", "queue"], ["web", "queue"])


@pytest.mark.parametrize("said", [_PROBLEM, _UNSURE, "I looked around."])
def test_no_fixer_unless_the_run_said_ok(strikes, said):
    _ready(strikes.db)
    strikes.off_then(said)
    assert strikes.fixers == []
    assert _fixing(strikes.db) == (None, 0)


def test_one_fixer_at_a_time_and_the_next_once_it_ends(strikes):
    _ready(strikes.db)
    strikes.off_then(_OK)
    strikes.off_then(_OK)
    assert len(strikes.fixers) == 1
    # The second strike's check waits, and the next heartbeat after the first fixer ends starts its fixer.
    assert monitor_fixer.pending(_state(strikes.db).to_fix) == ["web"]
    monitor_fixer.fixer_finished(strikes.db.a_user, strikes.db.action, strikes.fixers[0].fix)
    _beat(strikes)
    assert len(strikes.fixers) == 2


def test_a_fixer_gone_quiet_for_an_hour_no_longer_holds_the_next(strikes):
    _ready(strikes.db)
    strikes.off_then(_OK)
    strikes.db.cur.execute("UPDATE monitor_checks SET fixing_at = NOW() - INTERVAL '61 minutes', strikes = '{}'")
    strikes.off_then(_OK)
    assert len(strikes.fixers) == 2
    # The one that went quiet no longer holds the list.
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, strikes.fixers[0].fix, "web", None)


def test_at_most_three_fixers_a_day(strikes):
    _ready(strikes.db)
    recent = "jsonb_build_array(NOW() - INTERVAL '1 hour', NOW() - INTERVAL '2 hours', NOW() - INTERVAL '23 hours')"
    strikes.db.cur.execute("UPDATE monitor_checks SET fixes = " + recent)
    strikes.off_then(_OK)
    assert strikes.fixers == []
    # One a day old no longer counts, and is dropped: the check that waited gets its fixer.
    strikes.db.cur.execute("UPDATE monitor_checks SET fixes = jsonb_set(fixes, '{2}', "
                           "to_jsonb(NOW() - INTERVAL '25 hours'))")
    _beat(strikes)
    assert len(strikes.fixers) == 1
    assert _fixing(strikes.db) == (strikes.fixers[0].fix, 3)


def test_a_fixer_that_could_not_start_gives_its_slot_back_and_its_checks_wait_again(strikes):
    _ready(strikes.db)
    strikes.fixer_fails = True
    strikes.off_then(_OK)
    assert _fixing(strikes.db) == (None, 0)
    assert monitor_fixer.pending(_state(strikes.db).to_fix) == ["web"]
    strikes.fixer_fails = False
    _beat(strikes)
    assert [f.names for f in strikes.fixers] == [["web"]]


def test_no_fixer_for_a_monitor_turned_off_meanwhile(strikes):
    # A deleted one takes its runs with it, so its run never ends here.
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    context = strikes.started[0][2]
    strikes.db.cur.execute("UPDATE actions SET enabled = false WHERE id = %s", (strikes.db.action,))
    strikes.ended(context, _OK)
    assert strikes.fixers == []


def _held(d, token="token-1"):
    """A fixer holds the list, as its claim leaves it."""
    d.cur.execute("UPDATE monitor_checks SET fixing = %s, fixing_at = NOW() WHERE action_id = %s", (token, d.action))
    return token


def test_a_fix_replaces_its_one_check_which_starts_afresh_and_leaves_the_others(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"web\": 1, \"orders\": 1}', "
                           "seen = '[\"web\", \"orders\"]', errors = '{\"web\": 3, \"orders\": 1}', "
                           "to_fix = '{\"web\": {\"ran\": false, \"sent\": true}}'")
    token = _held(strikes.db)
    before = _commands(strikes.db)
    new = dict(before.commands["web"], command="get pods -n shop -o name")
    assert monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web", new)
    after = _commands(strikes.db)
    assert after.commands["web"]["command"] == "get pods -n shop -o name"
    assert after.commands["orders"] == before.commands["orders"]
    assert (after.state, after.strikes, after.seen) == ("ready", {"orders": 1}, ["orders"])
    state = _state(strikes.db)
    assert (state.errors, state.to_fix) == ({"orders": 1}, {})
    # The same fixer goes on to its next check, and no other run can.
    assert monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "orders", None)
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, "another", "web", None)
    assert set(_commands(strikes.db).commands) == {"web"}


def test_removing_the_last_check_leaves_the_monitor_with_none(strikes):
    _ready(strikes.db, [_CHECK])
    token = _held(strikes.db)
    assert monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "orders", None)
    after = _commands(strikes.db)
    assert (after.state, after.commands) == ("none", {})


def test_a_fixer_that_removed_the_last_check_can_still_add_one(strikes):
    _ready(strikes.db, [_CHECK])
    token = _held(strikes.db)
    assert monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "orders", None)
    assert monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, token, dict(_CHECK, name="fresh"))
    after = _commands(strikes.db)
    assert (after.state, set(after.commands)) == ("ready", {"fresh"})
    assert not monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, "another", dict(_CHECK, name="b"))


def test_a_run_that_fails_while_it_starts_gives_its_checks_back(strikes, monkeypatch):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}

    def fails_at_once(action_id, user_id, decision):
        strikes.ended(decision.trigger_context(), "", failed=True)
        return "run"

    monkeypatch.setattr(monitor_wake, "start", fails_at_once)
    _beat(strikes)
    assert "web" not in _row(strikes.db)["seen"]


def test_a_run_that_did_not_start_leaves_its_checks_to_start_the_next(strikes, monkeypatch):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    monkeypatch.setattr(monitor_wake, "start", lambda *a: "")
    _beat(strikes)
    assert "web" not in _row(strikes.db)["seen"]


def test_a_check_given_to_a_fixer_that_died_is_given_to_the_next(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET errors = '{\"web\": 2}', fixing = 'dead', "
                           "to_fix = '{\"web\": {\"ran\": false, \"sent\": true}}', fixing_at = NOW() - INTERVAL '5 minutes'")
    strikes.verdicts = {"web": _FORBIDDEN}
    _beat(strikes)
    assert strikes.fixers == []  # that fixer may still be going
    strikes.db.cur.execute("UPDATE monitor_checks SET fixing_at = NOW() - INTERVAL '3 hours'")
    _beat(strikes)
    assert [f.names for f in strikes.fixers] == [["web"]]


def test_a_fix_is_refused_when_the_sentence_changed_or_the_check_is_gone(strikes):
    _ready(strikes.db)
    token = _held(strikes.db)
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "gone", None)
    assert not monitor_fixer.was_right(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "gone")
    _new_sentence(strikes.db)
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web", None)
    assert not monitor_fixer.was_right(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web")
    assert set(_commands(strikes.db).commands) == {"orders", "web"}


def test_a_fix_is_refused_once_the_writer_has_saved_a_new_list(strikes):
    mark = _ready(strikes.db)
    token = _held(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET state = 'writing'")
    assert mc.save(strikes.db.a_user, strikes.db.action, mark, [_CHECK, dict(_CHECK, name="web")])
    strikes.db.cur.execute("UPDATE monitor_checks SET fixing = NULL")  # as the stale claim ends
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web", None)


def test_another_org_cannot_fix_a_check(strikes):
    _ready(strikes.db)
    token = _held(strikes.db)
    strikes.db.state["org"] = strikes.db.b_org
    assert not monitor_fixer.replace(strikes.db.b_user, strikes.db.action, strikes.db.old, token, "web", None)
    assert not monitor_fixer.was_right(strikes.db.b_user, strikes.db.action, strikes.db.old, token, "web")
    strikes.db.state["org"] = strikes.db.a_org
    assert set(_commands(strikes.db).commands) == {"orders", "web"}


def test_strikes_of_a_run_started_before_a_fix_do_not_reach_the_new_check(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    token = _held(strikes.db)
    new = dict(_commands(strikes.db).commands["web"], command="get pods -n shop -o name")
    assert monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web", new)
    assert strikes.ended(strikes.started[0][2], _OK) is None
    assert _strikes(strikes.db) == {}


# --- a run that failed -----------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["failed", "no verdict"])
def test_a_run_that_failed_or_gave_no_verdict_lets_the_next_heartbeat_start_another(strikes, how):
    _ready(strikes.db)
    strikes.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    _beat(strikes)
    _beat(strikes)
    assert (len(strikes.started), _state(strikes.db).seen) == (1, ["web"])
    # The model provider refused the run: nothing has looked at the failure.
    context = strikes.started[0][2]
    assert strikes.ended(context, _OK if how == "failed" else "I could not finish.", failed=how == "failed") == {}
    state = _state(strikes.db)
    assert (state.seen, state.strikes, state.to_fix) == ([], {}, {})
    _beat(strikes)
    assert len(strikes.started) == 2


def test_a_failed_run_for_a_lost_connection_is_started_again(strikes):
    _ready(strikes.db)
    strikes.verdicts = {"orders": _FORBIDDEN, "web": _FORBIDDEN}
    _beat(strikes)
    _beat(strikes)
    assert strikes.ended(strikes.started[0][2], "", failed=True) == {}
    assert _state(strikes.db).lost == []
    _beat(strikes)
    assert [context["lost"] for _a, _o, context in strikes.started] == [["onprem_kubectl c1"]] * 2
    assert len(strikes.told) == 1  # the notice is not sent again


# --- the fixer adds a check ------------------------------------------------------------------------

def test_a_fixer_adds_a_check_under_a_new_name_and_only_while_there_is_room(strikes, monkeypatch):
    _ready(strikes.db)
    token = _held(strikes.db)
    new = dict(_CHECK, name="nodes")
    assert monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, token, new)
    assert list(_commands(strikes.db).commands) == ["orders", "web", "nodes"]
    # Not over a check that is there, whatever its case, and not by a run that does not hold the list.
    assert not monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, token, dict(_CHECK, name="Web"))
    assert not monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, "another", dict(_CHECK, name="x"))
    monkeypatch.setattr(mc, "MAX_CHECKS", 3)
    with pytest.raises(mc.OrgFull):
        monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, token, dict(_CHECK, name="x"))
    assert len(_commands(strikes.db).commands) == 3


def test_a_list_written_again_is_no_longer_its_old_fixers(strikes):
    mark = _ready(strikes.db)
    token = _held(strikes.db)
    assert mc.save(strikes.db.a_user, strikes.db.action, mark, [_CHECK, dict(_CHECK, name="web")])
    assert not monitor_fixer.replace(strikes.db.a_user, strikes.db.action, strikes.db.old, token, "web", None)
    assert not monitor_fixer.add(strikes.db.a_user, strikes.db.action, strikes.db.old, token, dict(_CHECK, name="x"))


# --- the check was right: the monitor looks again ------------------------------------------------

def test_a_check_found_right_loses_its_strike_and_the_monitor_runs_once_more_when_the_fixer_ends(strikes):
    _ready(strikes.db)
    assert strikes.off_then(_OK) == {"web": 1}
    fixer, = strikes.fixers
    assert monitor_fixer.was_right(strikes.db.a_user, strikes.db.action, strikes.db.old, fixer.fix, "web")
    state = _state(strikes.db)
    assert (state.strikes, state.look_again, strikes.looks) == ({}, True, [])
    monitor_fixer.fixer_finished(strikes.db.a_user, strikes.db.action, fixer.fix)
    # The monitor's ordinary run, as its owner, told nothing about the check.
    assert strikes.looks == [(strikes.db.action, strikes.db.a_user, {"source": "second_look"})]
    assert _state(strikes.db).look_again is False
    # Once.
    _beat(strikes)
    assert len(strikes.looks) == 1


@pytest.mark.parametrize("blocked", ["a run is going", "no spare room"])
def test_a_second_look_that_cannot_start_is_started_by_a_later_heartbeat(strikes, blocked):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET look_again = TRUE")
    if blocked == "a run is going":
        _run(strikes.db, status="running")
    else:
        strikes.spare = False
    _beat(strikes)
    assert strikes.looks == []
    assert _state(strikes.db).look_again is True
    strikes.db.cur.execute("UPDATE action_runs SET status = 'success' WHERE action_id = %s", (strikes.db.action,))
    strikes.spare = True
    _beat(strikes)
    assert len(strikes.looks) == 1


def test_a_second_look_gives_no_strikes_and_runs_on_the_main_model(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET strikes = '{\"web\": 1}'")
    assert strikes.ended({"source": "second_look"}, _OK) is None
    assert _strikes(strikes.db) == {"web": 1}


def test_no_second_look_while_checks_are_switched_off(strikes, monkeypatch):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET look_again = TRUE")
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert monitor_wake.look_again(strikes.db.a_user, strikes.db.action) == ""
    assert strikes.looks == []


def test_no_second_look_for_a_monitor_paused_meanwhile(strikes):
    _ready(strikes.db)
    strikes.db.cur.execute("UPDATE monitor_checks SET look_again = TRUE")
    strikes.db.cur.execute("UPDATE actions SET enabled = false WHERE id = %s", (strikes.db.action,))
    assert monitor_wake.look_again(strikes.db.a_user, strikes.db.action) == ""
    assert strikes.looks == []


# --- found in review -----------------------------------------------------------------------------

def test_a_list_a_fixer_changed_while_the_checks_ran_gets_none_of_the_old_answers(heart, monkeypatch):
    from services.detection import execution

    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    judge = execution.judge

    def replaced_meanwhile(check, *args, **kwargs):
        heart.db.cur.execute("UPDATE monitor_checks SET updated_at = clock_timestamp()")
        return judge(check, *args, **kwargs)

    monkeypatch.setattr(execution, "judge", replaced_meanwhile)
    _beat(heart)
    assert heart.started == []
    assert _row(heart.db)["seen"] == []


@pytest.mark.parametrize("change", [
    "UPDATE actions SET instructions = 'Tell me if payments stop'",
    "UPDATE actions SET enabled = false",
])
def test_a_monitor_edited_or_paused_while_the_checks_ran_starts_no_run_on_their_answers(heart, monkeypatch, change):
    from services.detection import execution

    _ready(heart.db)
    heart.verdicts = {"web": Verdict(STATUS_FAIL, observed="0")}
    judge = execution.judge

    def changed_meanwhile(check, *args, **kwargs):
        heart.db.cur.execute(change + " WHERE id = %s", (heart.db.action,))
        return judge(check, *args, **kwargs)

    monkeypatch.setattr(execution, "judge", changed_meanwhile)
    _beat(heart)
    assert heart.started == []


def test_a_paused_monitor_cannot_be_saved_into(db):
    mark = _ready(db)
    db.cur.execute("UPDATE actions SET enabled = false WHERE id = %s", (db.action,))
    assert mc.save(db.a_user, db.action, mark, [_CHECK]) is False


def _has_checks(d):
    from routes.actions import actions_routes

    monitors = {d.action: {}}
    actions_routes._attach_has_checks(d.cur, monitors)
    return monitors[d.action].get("has_checks", False)


def test_the_page_says_sooner_only_while_a_check_can_start_a_run(db):
    assert not _has_checks(db)
    _ready(db)
    assert _has_checks(db)
    db.cur.execute("UPDATE monitor_checks SET strikes = '{\"orders\": 2, \"web\": 1}'")
    assert _has_checks(db)
    db.cur.execute("UPDATE monitor_checks SET strikes = '{\"orders\": 2, \"web\": 2}'")
    assert not _has_checks(db)


def _listed(d):
    from routes.actions import actions_routes

    monitors = {d.action: {"checks": []}}
    actions_routes._attach_has_checks(d.cur, monitors)
    return monitors[d.action]["checks"]


def test_the_page_lists_each_check_with_its_state_and_nothing_it_read(db):
    _ready(db)
    db.cur.execute("UPDATE monitor_checks SET strikes = '{\"orders\": 2}', seen = '[\"web\"]'")
    assert _listed(db) == [{"name": "orders", "state": "paused"}, {"name": "web", "state": "off"}]
    db.cur.execute("UPDATE monitor_checks SET strikes = '{}', seen = '[]'")
    assert _listed(db) == [{"name": "orders", "state": "ok"}, {"name": "web", "state": "ok"}]
    # One failed heartbeat is not yet a check that cannot run.
    db.cur.execute("UPDATE monitor_checks SET errors = '{\"orders\": 1, \"web\": 2}'")
    assert _listed(db) == [{"name": "orders", "state": "ok"}, {"name": "web", "state": "broken"}]


def _by(checks=(), **more):
    return dict({"checks": list(checks), "recovered": False, "lost": [], "second_look": False}, **more)


@pytest.mark.parametrize("context, said", [
    ({"source": "checks", "off": ["web"], "lost": [], "read": {"web": "0"}}, _by(["web"])),
    ({"source": "checks", "recovered": ["web"]}, _by(["web"], recovered=True)),
    ('{"source": "checks", "off": ["web"]}', _by(["web"])),
    ({"source": "checks", "off": [], "lost": ["onprem_kubectl c1", "aws"]}, _by(lost=["onprem_kubectl", "aws"])),
    ({"source": "second_look"}, _by(second_look=True)),
    ({"source": "schedule"}, None),
    (None, None),
])
def test_the_page_is_told_which_checks_started_the_latest_run(context, said):
    from routes.actions import actions_routes

    assert actions_routes._started_by(context) == said


def test_the_page_does_not_say_sooner_once_the_owner_has_left_the_org(db):
    _ready(db)
    db.cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (db.b_org, db.a_user))
    assert not _has_checks(db)
    assert _listed(db) == []


@pytest.mark.parametrize("made, whose", [(True, True), (False, None)])
def test_the_checks_of_a_monitor_aurora_made_run_with_aurora_s_access(heart, monkeypatch, made, whose):
    from services.detection import execution
    from utils.auth import connector_access as ca

    _ready(heart.db)
    asked, seen = [], []
    monkeypatch.setattr(ca, "_made_by_aurora", lambda user, action: asked.append((user, action)) or made)
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, _team: [])
    monkeypatch.setattr(execution, "judge", lambda *a, **k: (
        seen.append(ca.pinned_access() and ca.pinned_access().is_aurora), Verdict(STATUS_PASS, observed="2"))[1])
    assert len(_beat(heart)) == 2
    assert asked == [(heart.db.a_user, heart.db.action)]
    assert seen == [whose, whose]
    assert ca.pinned_access() is None
