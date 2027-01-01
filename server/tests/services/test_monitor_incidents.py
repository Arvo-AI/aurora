"""What a monitor's verdict does: PROBLEM opens one incident, later runs are added, OK closes it."""
import json
import sys
from datetime import datetime
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from routes.actions import actions_routes
from services.actions import executor, monitor_incidents
from services.actions.monitor_study import study_title

CONFIG = {"monitor": True}


@pytest.fixture(autouse=True)
def monitors_are_actions(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")


def _action(config=None, name="Watch shop"):
    return {"id": "a1", "name": name, "instructions": "Watch the shop",
            "trigger_config": CONFIG if config is None else config}


# --- which monitors open incidents: all of them, there is no setting -------------------------------

def test_no_setting_is_kept_for_it():
    kept = actions_routes._schedule_config({"monitor": True, "incidents": True}, 3600)
    assert kept == {"interval_seconds": 3600, "monitor": True}


# --- what the investigation is handed ------------------------------------------------------------

def test_the_investigation_is_told_what_the_monitor_saw():
    text = monitor_incidents.incident_description(
        _action(), "orders stopped being processed.", "I looked.\nVERDICT: PROBLEM orders stopped.")
    assert "No person or alert reported this." in text
    assert "Monitor: Watch shop" in text and "What it was asked to watch: Watch the shop" in text
    assert "What it said: orders stopped being processed." in text
    assert "VERDICT: PROBLEM orders stopped." in text
    assert "First confirm whether this is a real problem." in text


def test_the_investigation_is_told_where_the_monitors_study_is():
    action = _action()
    text = monitor_incidents.incident_description(action, "slow.", "VERDICT: PROBLEM slow.")
    assert 'saved in memory as "%s"' % study_title(action) in text


def test_a_long_last_message_keeps_its_end_where_the_verdict_is():
    said = "x" * 5000 + "\nVERDICT: PROBLEM at the end."
    text = monitor_incidents.incident_description(_action(), "at the end.", said)
    assert "VERDICT: PROBLEM at the end." in text and len(text) < 3700


def test_the_title_says_what_is_wrong():
    assert monitor_incidents.incident_title("Watch shop", "orders stopped.") == \
        "Aurora monitor: Watch shop: orders stopped."
    assert monitor_incidents.incident_title("n" * 200, None) == "Aurora monitor: %s: found a problem" % ("n" * 80)


# --- what a later run is handed ------------------------------------------------------------------

def _raised(**changes):
    row = {"id": "i1", "status": "analyzed", "title": "Aurora monitor: Watch shop: orders stopped.",
           "started_at": datetime(2026, 12, 11, 4, 21), "resolved_at": None,
           "aurora_status": "complete", "found": "The orders worker was scaled to zero.", "runs": 3}
    row.update(changes)
    return row


def test_a_monitor_that_never_raised_anything_is_told_nothing():
    assert monitor_incidents.later_lines(None) == []
    assert monitor_incidents.later_lines([]) == []


def test_a_later_run_sees_the_open_incident_and_what_was_found():
    text = "\n".join(monitor_incidents.later_lines([_raised()]))
    assert "- Open since 2026-12-11 04:21 UTC, reported by 3 of your runs: Aurora monitor: Watch shop: orders stopped." in text
    assert "  The investigation found: The orders worker was scaled to zero." in text
    assert "Your run is added to that incident" in text and "one is opened" in text
    # The verdict stays about what it sees: gone means OK, whatever fixed it, and that closes the incident.
    assert "What you raised is gone and nothing else is wrong: end with OK" in text
    assert "That closes the incident" in text
    assert "found nothing wrong" in text and "in your document" in text


def test_a_closed_incident_is_shown_without_the_open_rules():
    text = "\n".join(monitor_incidents.later_lines([
        _raised(status="resolved", resolved_at=datetime(2026, 12, 11, 5, 2), runs=1)]))
    assert "- Closed 2026-12-11 05:02 UTC, opened 2026-12-11 04:21 UTC, reported by 1 of your runs:" in text
    assert "One is open" not in text
    assert "found nothing wrong" in text


def test_an_unfinished_investigation_is_not_shown_as_a_finding():
    for state in ("idle", "queued", "running"):
        lines = monitor_incidents.later_lines([_raised(aurora_status=state, found="first summary of the alert")])
        assert "  The investigation has not finished yet." in lines
        assert "first summary of the alert" not in "\n".join(lines)
    assert "  The investigation did not finish." in monitor_incidents.later_lines([_raised(aurora_status="error")])
    assert "  The investigation finished without a written report." in \
        monitor_incidents.later_lines([_raised(found=None)])
    long = "\n".join(monitor_incidents.later_lines([_raised(found="y" * 4000)]))
    assert "y" * 1500 in long and "y" * 1501 not in long


def test_the_prompt_carries_the_incidents_between_the_study_and_the_monitor_section():
    action = _action()
    prompt, _ = executor.build_action_prompt(action, {}, "the study", [_raised()])
    study, incidents, monitor = (prompt.index(h) for h in ("## Study", "## Incidents", "## Monitor"))
    assert study < incidents < monitor
    # Nothing raised, nothing added: the prompt is the one the monitor had before.
    plain, _ = executor.build_action_prompt(action, {}, "the study", None)
    assert "## Incidents" not in plain
    assert plain == executor.build_action_prompt(action, {}, "the study")[0]


# --- acting on a verdict -------------------------------------------------------------------------

def _messages(verdict_line):
    return [{"sender": "user", "text": "run"}, {"sender": "bot", "text": "I looked at the shop.\n" + verdict_line}]


@pytest.fixture
def db(monkeypatch):
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(monitor_incidents, "db_pool", pool)
    monkeypatch.setattr(monitor_incidents, "set_rls_context", lambda *a, **k: "org-1")
    rca = ModuleType("chat.backend.agent.tools.trigger_rca_tool")
    rca.trigger_rca = MagicMock(return_value=json.dumps({"status": "ok", "incident_id": "i-new"}))
    monkeypatch.setitem(sys.modules, "chat.backend.agent.tools.trigger_rca_tool", rca)
    sse = ModuleType("routes.incidents_sse")
    sse.broadcast_incident_update_to_user_connections = MagicMock()
    monkeypatch.setitem(sys.modules, "routes.incidents_sse", sse)
    db.cur, db.conn, db.rca, db.sse = cur, conn, rca.trigger_rca, sse.broadcast_incident_update_to_user_connections
    return db


def _finish(db, verdict_line, open_incident=None, config=None, alert=None):
    """Run after_run for a run whose last message ends with verdict_line.

    open_incident is the open incident this monitor opened, alert an alert attached to it.
    """
    run = ("Watch shop", "Watch the shop", CONFIG if config is None else config, _messages(verdict_line), None)
    db.cur.fetchone.side_effect = [run, open_incident, alert]
    return monitor_incidents.after_run("u1", "a1", "run-1", "s1")


def _statements(db):
    return [" ".join(call.args[0].split()) for call in db.cur.execute.call_args_list]


def _wrote(db, start):
    return [s for s in _statements(db) if s.startswith(start)]


def test_a_problem_with_nothing_open_opens_an_incident_and_starts_its_investigation(db):
    assert _finish(db, "VERDICT: PROBLEM orders stopped.") == ("opened", "i-new")
    sent = db.rca.call_args.kwargs
    assert sent["title"] == "Aurora monitor: Watch shop: orders stopped."
    assert "What it said: orders stopped." in sent["issue_description"]
    # The incident is refused rather than created in another org, and a retry finds the same one.
    assert sent["user_id"] == "u1" and sent["expected_org_id"] == "org-1"
    assert sent["dedupe_key"] == "monitor-run:run-1" and sent["session_id"] == "s1"
    link = [c for c in db.cur.execute.call_args_list if "UPDATE action_runs SET incident_id" in c.args[0]]
    assert link and link[0].args[1] == ("i-new", "run-1", "org-1")
    db.conn.commit.assert_called()


@pytest.mark.parametrize("session, by_aurora", [((True,), True), ((False,), False), (None, False)])
def test_the_investigation_is_auroras_only_when_the_run_was(db, session, by_aurora):
    _finish(db, "VERDICT: PROBLEM orders stopped.", alert=session)
    assert db.rca.call_args.kwargs["by_aurora"] is by_aurora


# --- an incident is the monitor's own only when one of its runs opened it --------------------------

def _marks(db):
    return [c for c in db.cur.execute.call_args_list if "UPDATE action_runs SET trigger_context" in c.args[0]]


def test_the_run_that_opens_an_incident_is_marked_as_its_opener(db):
    _finish(db, "VERDICT: PROBLEM orders stopped.")
    (mark,) = _marks(db)
    assert json.loads(mark.args[1][0]) == {"opened_incident": True}
    assert mark.args[1][1:] == ("run-1", "org-1")
    # Added to what the run already holds (where it was started from, whether it was the study).
    assert "COALESCE(trigger_context, '{}'::jsonb) ||" in mark.args[0]


def test_a_run_added_to_an_open_incident_is_not_marked(db):
    _finish(db, "VERDICT: PROBLEM still stopped.", open_incident=("i-open", "analyzed"))
    assert _marks(db) == []


def test_only_an_incident_this_monitor_opened_counts_as_its_open_one():
    # A run started from someone else's incident (POST /trigger with incident_id) holds that
    # incident's id and no mark: it is never added to and never closed.
    sql = " ".join(monitor_incidents._OPEN_SQL.split())
    assert "r.trigger_context->>'opened_incident' = 'true'" in sql
    assert "r.action_id = %s" in sql


def test_only_incidents_this_monitor_opened_are_shown_to_its_later_runs():
    sql = " ".join(monitor_incidents._RAISED_SQL.split())
    assert "EXISTS (SELECT 1 FROM action_runs o WHERE o.action_id = r.action_id AND o.incident_id = i.id " \
           "AND o.trigger_context->>'opened_incident' = 'true')" in sql


def test_a_problem_while_one_is_open_is_added_to_it_and_opens_nothing(db):
    assert _finish(db, "VERDICT: PROBLEM still stopped.", open_incident=("i-open", "analyzed")) == ("added", "i-open")
    db.rca.assert_not_called()
    link = [c for c in db.cur.execute.call_args_list if "UPDATE action_runs SET incident_id" in c.args[0]]
    assert link[0].args[1] == ("i-open", "run-1", "org-1")
    assert _wrote(db, "UPDATE incidents SET updated_at")


def test_two_runs_of_one_monitor_cannot_both_find_nothing_open(db):
    _finish(db, "VERDICT: PROBLEM orders stopped.")
    statements = _statements(db)
    lock = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s)
    looked = next(i for i, s in enumerate(statements) if "i.status IN ('investigating', 'analyzed')" in s)
    assert lock < looked
    assert db.cur.execute.call_args_list[lock].args[1] == ("monitor-incident:a1",)


@pytest.mark.parametrize("hours, opens", [(1, False), (-1, True)])
def test_a_muted_monitor_opens_no_incident(db, hours, opens):
    from datetime import datetime, timedelta, timezone

    until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    assert bool(_finish(db, "VERDICT: PROBLEM customers cannot pay.", config={**CONFIG, "muted_until": until})) is opens
    assert db.rca.called is opens


def test_ok_closes_the_open_incident_without_a_person(db):
    assert _finish(db, "VERDICT: OK orders are flowing.", open_incident=("i-open", "investigating")) == ("closed", "i-open")
    db.rca.assert_not_called()
    closed = [c for c in db.cur.execute.call_args_list if "SET status = 'resolved'" in c.args[0]]
    assert closed[0].args[1] == ("i-open", "org-1")
    event = [c for c in db.cur.execute.call_args_list if "INSERT INTO incident_lifecycle_events" in c.args[0]][0]
    assert event.args[1][:4] == ("i-open", "u1", "org-1", "investigating")
    assert json.loads(event.args[1][4]) == {"by": "monitor", "action_id": "a1", "run_id": "run-1"}
    db.sse.assert_called_once()
    assert not _wrote(db, "UPDATE action_runs")


def test_a_monitor_about_to_be_deleted_closes_the_incident_it_has_open(db):
    db.cur.fetchone.side_effect = [("i-open", "investigating"), None]
    assert monitor_incidents.close_for_deleted(db.cur, "org-1", "u1", "a1") == "i-open"
    closed = [c for c in db.cur.execute.call_args_list if "SET status = 'resolved'" in c.args[0]]
    assert closed[0].args[1] == ("i-open", "org-1")
    event = [c for c in db.cur.execute.call_args_list if "INSERT INTO incident_lifecycle_events" in c.args[0]][0]
    assert json.loads(event.args[1][4]) == {"by": "monitor", "action_id": "a1", "run_id": ""}
    # One at a time with the monitor's runs, so a run that ends now cannot open another beside it.
    assert any("pg_advisory_xact_lock" in s for s in _statements(db))
    # In the caller's transaction: it is the caller that commits, and says so afterwards.
    db.conn.commit.assert_not_called()
    db.sse.assert_not_called()
    monitor_incidents.announce_closed("u1", "org-1", "i-open")
    db.sse.assert_called_once()


def test_ok_leaves_an_incident_open_when_a_real_alert_is_attached_to_it(db):
    assert _finish(db, "VERDICT: OK orders are flowing.", open_incident=("i-open", "investigating"), alert=(1,)) is None
    looked = [c for c in db.cur.execute.call_args_list if "FROM incident_alerts" in c.args[0]]
    assert len(looked) == 1
    assert looked[0].args[1] == ("i-open", "monitor")
    assert not _wrote(db, "UPDATE") and not _wrote(db, "INSERT")
    db.sse.assert_not_called()


def test_a_problem_is_still_added_to_an_incident_with_an_alert_attached(db):
    assert _finish(db, "VERDICT: PROBLEM still stopped.", open_incident=("i-open", "investigating"), alert=(1,)) == ("added", "i-open")
    assert not [c for c in db.cur.execute.call_args_list if "FROM incident_alerts" in c.args[0]]


def test_ok_with_nothing_open_changes_nothing(db):
    assert _finish(db, "VERDICT: OK all fine.") is None
    assert not _wrote(db, "UPDATE") and not _wrote(db, "INSERT")
    db.sse.assert_not_called()


def test_unsure_changes_nothing(db):
    assert _finish(db, "VERDICT: UNSURE could be a planned pause.", open_incident=("i-open", "analyzed")) is None
    db.rca.assert_not_called()
    assert len(db.cur.execute.call_args_list) == 1  # only the read of the run


def test_a_run_with_no_verdict_line_changes_nothing(db):
    assert _finish(db, "I could not finish looking.") is None
    db.rca.assert_not_called()


def test_a_problem_from_any_monitor_opens_an_incident_and_no_setting_can_stop_it(db):
    assert _finish(db, "VERDICT: PROBLEM orders stopped.", config={"monitor": True, "incidents": False}) == ("opened", "i-new")


def test_an_action_that_is_not_a_monitor_opens_nothing(db):
    assert _finish(db, "VERDICT: PROBLEM orders stopped.", config={"interval_seconds": 3600}) is None
    db.rca.assert_not_called()
    assert len(db.cur.execute.call_args_list) == 1


def test_a_marked_action_on_an_install_without_these_monitors_opens_nothing(db, monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "legacy")
    assert _finish(db, "VERDICT: PROBLEM orders stopped.") is None
    db.rca.assert_not_called()


def test_an_incident_that_could_not_be_opened_leaves_the_run_unlinked_so_the_next_one_tries_again(db):
    db.rca.return_value = json.dumps({"error": "Rate limited"})
    assert _finish(db, "VERDICT: PROBLEM orders stopped.") is None
    assert not _wrote(db, "UPDATE action_runs")


def test_settings_and_messages_stored_as_text_are_read(db):
    run = ("Watch shop", "Watch the shop", json.dumps(CONFIG),
           json.dumps(_messages("VERDICT: PROBLEM orders stopped.")), None)
    db.cur.fetchone.side_effect = [run, None, (True,)]
    assert monitor_incidents.after_run("u1", "a1", "run-1", "s1") == ("opened", "i-new")


def test_a_failure_here_never_reaches_the_run(db):
    db.cur.execute.side_effect = RuntimeError("database gone")
    assert monitor_incidents.after_run("u1", "a1", "run-1", "s1") is None
    db.cur.execute.side_effect = None
    db.cur.fetchone.side_effect = [None]
    assert monitor_incidents.after_run("u1", "a1", "run-missing", "s1") is None


def test_the_monitors_incidents_are_read_newest_first(db):
    db.cur.fetchall.return_value = [
        ("i2", "analyzed", "t2", datetime(2026, 12, 11, 4, 21), None, "complete", "found it", 2)]
    rows = monitor_incidents.raised("u1", "a1")
    assert rows == [{"id": "i2", "status": "analyzed", "title": "t2", "started_at": datetime(2026, 12, 11, 4, 21),
                     "resolved_at": None, "aurora_status": "complete", "found": "found it", "runs": 2}]
    assert db.cur.execute.call_args.args[1] == ("a1", "org-1", "org-1", monitor_incidents.SHOWN)


# --- dispatch ------------------------------------------------------------------------------------

@pytest.fixture
def rig(monkeypatch):
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(executor, "db_pool", pool)
    monkeypatch.setattr(executor, "set_rls_context", lambda *a, **k: "org-1")
    monkeypatch.setattr(executor, "_create_run", lambda *a, **k: "run-1")
    monkeypatch.setattr(executor, "_update_run", lambda *a, **k: None)
    task = ModuleType("chat.background.task")
    task.is_background_chat_allowed = lambda user_id: True
    task.create_background_chat_session = MagicMock(return_value="s1")
    task.run_background_chat = MagicMock()
    monkeypatch.setitem(sys.modules, "chat.background.task", task)
    rig.cur, rig.task = cur, task
    rig.raised = MagicMock(return_value=[_raised()])
    monkeypatch.setattr(executor, "raised_incidents", rig.raised)
    monkeypatch.setattr(executor, "saved_study", MagicMock(return_value=None))
    monkeypatch.setattr(executor, "for_run", lambda user_id, action, study: (None, study))  # made by a person
    return rig


def _dispatch(rig, config):
    rig.cur.fetchone.return_value = ("a1", "org-1", "Watch shop", "Watch the shop", "ask", config, True)
    executor.dispatch_action("a1", "u1", None)
    return rig.task.run_background_chat.delay.call_args.kwargs["initial_message"]


def test_a_run_of_a_monitor_is_handed_what_it_raised(rig):
    prompt = _dispatch(rig, {"monitor": True})
    rig.raised.assert_called_once_with("u1", "a1")
    assert "## Incidents" in prompt and "The orders worker was scaled to zero." in prompt


def test_an_action_that_is_not_a_monitor_is_not_looked_up(rig):
    assert "## Incidents" not in _dispatch(rig, {"interval_seconds": 3600})
    rig.raised.assert_not_called()


def test_a_run_still_starts_when_its_incidents_cannot_be_read(rig):
    rig.raised.side_effect = RuntimeError("database gone")
    assert "## Incidents" not in _dispatch(rig, {"monitor": True})
    rig.task.run_background_chat.delay.assert_called_once()


@pytest.mark.parametrize("source_type, charged", [("monitor", False), ("chat", True)])
def test_a_monitors_incident_takes_no_second_background_slot(monkeypatch, source_type, charged):
    # Its run took one. Charged again, a failure that wakes many monitors at once loses incidents.
    import importlib

    from chat.backend.agent.tools import trigger_rca_tool
    from utils.db.connection_pool import db_pool

    # The module the code's own import gets, which another test may have replaced.
    task = importlib.import_module("chat.background.task")
    asked = []
    monkeypatch.setattr(task, "is_background_chat_allowed", lambda user_id: asked.append(user_id) or False)
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda _uid: "org-a")
    reached = []

    def connection():
        reached.append(True)
        raise RuntimeError("stop before the incident is written")

    monkeypatch.setattr(db_pool, "get_admin_connection", connection)
    result = json.loads(trigger_rca_tool.trigger_rca(
        issue_description="checkout is down", user_id="user-1", expected_org_id="org-a",
        source_type=source_type, dedupe_key="monitor-run:r1",
    ))
    assert asked == (["user-1"] if charged else [])
    assert bool(reached) is not charged
    if charged:
        assert "Rate limited" in result["error"]
    else:
        assert "Rate limited" not in result.get("error", "")
