"""Automatic monitors without a database: the switch, starting the run, and the answer in Slack."""
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services.actions import auto_monitors as am

ROW = "3f0c2f0e-6a57-4f0b-9c55-0a1d6f1d2b77"


@pytest.mark.parametrize("switch, version, on", [
    ("true", "actions", True), ("TRUE", "", True), ("", "actions", True), ("false", "actions", False),
    (" False ", "actions", False), ("true", "legacy", False), ("", "legacy", False), ("true", "off", False),
    ("yes", "actions", True),
])
def test_it_is_on_unless_switched_off_and_only_where_monitors_are_actions(monkeypatch, switch, version, on):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", switch)
    monkeypatch.setenv("MONITORING_VERSION", version)
    assert am.enabled() is on


@pytest.mark.parametrize("meta, background, its", [
    ({"source": "auto_monitors", "trigger": "discovery"}, True, True),
    ({"source": "auto_monitors"}, False, False),
    ({"source": "prediscovery", "trigger": "scheduled"}, True, False),
    ({"source": "action"}, True, False), (None, True, False),
])
def test_only_its_own_background_run_is_its_run(meta, background, its):
    assert am.is_its_run(SimpleNamespace(trigger_metadata=meta, is_background=background)) is its


@pytest.fixture
def world(monkeypatch):
    from utils.auth import enforcer, stateless_auth
    from utils.cache import redis_client
    from utils.db import connection_pool

    w = SimpleNamespace(queued=[], held={}, holds=[], admins=["viewer-made-admin", "admin-2"], may_write={"admin-2", "asker"}, redis=True,
                        slots=True, slots_asked=[])

    class Redis:
        def set(self, key, value, nx=False, ex=None):
            if nx and key in w.held:
                return None
            w.held[key] = value
            w.holds.append((key, ex))
            return True

        def get(self, key):
            return w.held.get(key)

        def exists(self, key):
            return int(key in w.held)

        def expire(self, key, ex):
            w.holds.append((key, ex))

        def delete(self, key):
            w.held.pop(key, None)

    cur = MagicMock()
    cur.fetchall.side_effect = lambda: [(a,) for a in w.admins]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "true")
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.setattr(connection_pool.db_pool, "get_admin_connection", lambda: conn)
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user, fresh=False: "org-1")
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda user, org, obj, act: user in w.may_write)
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: Redis() if w.redis else None)
    monkeypatch.setitem(sys.modules, "chat.intake_limit", SimpleNamespace(
        consume_background_chat_slot=lambda user, redis: w.slots_asked.append(user) or w.slots))
    monkeypatch.setitem(sys.modules, "chat.background.prediscovery_task", SimpleNamespace(
        run_auto_monitors=SimpleNamespace(apply_async=lambda kwargs, **how: w.queued.append({**kwargs, **how}))))
    return w


def test_the_run_starts_as_the_first_admin_who_may_own_monitors(world):
    assert am.start("someone") == am.STARTED
    assert world.queued == [{"user_id": "admin-2", "trigger": "discovery", "reply": None, "org_id": "org-1",
                             "hold": world.held["auto-monitors:run:org-1"], "asked_by": ""}]
    # Nobody asked for it, so it counts against nobody's runs.
    assert world.slots_asked == []


def test_the_run_after_a_discovery_a_person_set_off_is_held_to_what_that_person_may_read(world):
    assert am.start("someone", by="the one who connected it") == am.STARTED
    assert (world.queued[0]["trigger"], world.queued[0]["asked_by"]) == ("discovery", "the one who connected it")
    assert world.slots_asked == []


def test_a_run_a_person_asks_for_counts_against_the_runs_they_may_start(world):
    world.slots = False
    assert am.start("someone", asked=True) == am.TOO_MANY
    assert (world.queued, world.held) == ([], {})
    world.slots = True
    assert am.start("someone", asked=True) == am.STARTED
    assert world.slots_asked == ["someone", "someone"]
    # One that only hears "already running" has used none.
    assert am.start("someone", asked=True) == am.RUNNING
    assert len(world.slots_asked) == 2


def test_a_second_start_waits_until_the_first_run_is_over(world):
    assert am.start("someone") == am.STARTED
    assert am.start("someone", asked=True) == am.RUNNING
    # Only the run that has the org frees it.
    am.finished("org-1", "another run")
    assert am.start("someone", asked=True) == am.RUNNING
    am.finished("org-1", world.queued[0]["hold"])
    reply = {"user_id": "someone", "session_id": "chat-1", "source": "text", "phone": "+15550100"}
    assert am.start("someone", asked=True, reply=reply) == am.STARTED
    assert [(q["trigger"], q["reply"]) for q in world.queued] == [("discovery", None), ("asked", reply)]
    # The run reads only what the one who asked may read; after a discovery nobody set off, what Aurora may.
    assert [q["asked_by"] for q in world.queued] == ["", "someone"]
    # Someone waits for the run they asked for; the one after discovery takes its turn.
    assert [q.get("queue") for q in world.queued] == [None, "high"]


def test_nothing_starts_with_the_switch_off_or_with_no_admin(world, monkeypatch):
    world.may_write = set()
    assert am.start("someone") == am.NO_OWNER
    world.may_write = {"admin-2"}
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    assert am.start("someone") == am.OFF
    assert world.queued == []
    assert world.held == {}


def test_a_run_that_could_not_be_queued_does_not_hold_up_the_next(world, monkeypatch):
    def down(**_):
        raise RuntimeError("broker down")

    monkeypatch.setitem(sys.modules, "chat.background.prediscovery_task", SimpleNamespace(
        run_auto_monitors=SimpleNamespace(apply_async=down)))
    with pytest.raises(RuntimeError):
        am.start("someone")
    assert world.held == {}


def test_a_run_holds_its_org_while_it_goes_and_a_dead_worker_frees_it_within_minutes(world, monkeypatch):
    monkeypatch.setattr(am, "_HOLD_BEAT_SECONDS", 0.01)
    am.start("someone")
    queued_for = world.holds[-1][1]
    world.held.clear()  # the hold ran out while the run waited its turn
    with am.held("org-1", world.queued[0]["hold"]) as has_org:
        assert has_org is True
        assert am.start("someone", asked=True) == am.RUNNING
        before = len(world.holds)
        for _ in range(200):
            if len(world.holds) > before:
                break
            time.sleep(0.01)
        assert len(world.holds) > before  # the beat renews it
    # A run that is going holds the org for minutes at a time: that is all a dead worker leaves behind.
    assert world.holds[-1] == ("auto-monitors:run:org-1", 150)
    assert queued_for == 600
    beats = len(world.holds)
    time.sleep(0.05)
    assert len(world.holds) == beats  # and the beat stops with the run


@pytest.mark.parametrize("timeout, held_for", [("120", 180), ("3600", 600), ("10800", 600)])
def test_a_run_lost_in_the_queue_holds_the_org_for_ten_minutes_at_most(world, monkeypatch, timeout, held_for):
    monkeypatch.setenv("INVESTIGATION_TIMEOUT_SECONDS", timeout)
    am.start("someone")
    assert world.holds[-1] == ("auto-monitors:run:org-1", held_for)
    # One that was only slow still takes the org when its turn comes.
    world.held.clear()
    with am.held("org-1", world.queued[0]["hold"]) as has_org:
        assert has_org is True
        assert world.held == {"auto-monitors:run:org-1": world.queued[0]["hold"]}


@pytest.mark.parametrize("asked", [False, True])
def test_without_redis_the_run_still_starts(world, asked):
    world.redis = False
    assert am.start("someone", asked=asked) == am.STARTED
    assert len(world.queued) == 1
    # And it runs: with nothing to hold the org by, no other run can be found to have it.
    with am.held("org-1", world.queued[0]["hold"]) as has_org:
        assert has_org is True
    am.finished("org-1", world.queued[0]["hold"])


def test_names_in_a_post_cannot_mention_or_link_anyone():
    gone = am.gone_text("<!here>", "<!channel>", "<@U1>")
    for mark in ("<!here>", "<!channel>", "<@U1>"):
        assert mark not in gone
    assert "<!everyone>" not in am.unreadable_text(["<!everyone>"])


def test_the_question_counts_the_monitors_that_go_with_the_system():
    assert "Delete the monitor? Delete also closes the incident it has open" in am.gone_text("checkout")
    assert "Delete the monitor and the one of its part?" in am.gone_text("checkout", parts=1)
    several = am.gone_text("checkout", parts=3)
    assert "Delete the monitor and the 3 of its parts? Delete also closes the incidents they have open" in several
    assert "Keep leaves them running" in several


_ONE = ("I now study it and add a monitor for each of its parts. They show on the Monitoring page as the study ends: "
        "that can take about half an hour.")
_MORE = ("I now study each one and add a monitor for each of its parts. They show on the Monitoring page as each study "
         "ends: the first within about half an hour, all of them can take a few hours.")


@pytest.mark.parametrize("made, ok, said", [
    ([("checkout", "w"), ("search", "")], True, "I set up 2 monitors: checkout, search. " + _MORE),
    ([], True, "I looked at what is connected and found nothing that needs a new monitor."),
    ([], False, "I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry."),
    ([("checkout", "")], False, "I set up a monitor: checkout. " + _ONE + " I could not finish, so "
                                "there may be more: ask me again to go on."),
])
def test_the_person_who_asked_hears_what_came_of_it(made, ok, said, monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert am.result_text(made, [], [], ok) == said


@pytest.mark.parametrize("made, counts, said", [
    (1, {"found": 9, "covered": 6}, "I found 9 systems. 6 of them already had a working alert. I set up a monitor"),
    (0, {"found": 1, "covered": 1}, "I found 1 system. 1 of them already had a working alert. Nothing needs a new monitor."),
    (1, {"found": 3, "covered": 0}, "I found 3 systems. None of them had a working alert. I set up a monitor"),
    # Numbers that cannot be right are left out, and so are none.
    (1, {"found": 3, "covered": 3}, "I set up a monitor"), (1, {"found": 3, "covered": -1}, "I set up a monitor"),
    (0, {"found": 0, "covered": 0}, "I looked at what is connected"), (1, {"found": "9", "covered": 1}, "I set up a monitor"),
    (1, None, "I set up a monitor"),
])
def test_the_result_says_how_many_systems_there_are_and_how_many_had_an_alert(made, counts, said):
    assert am.result_text([("checkout", "")] * made, [], [], True, False, counts).startswith(said)


def test_without_checks_no_parts_are_promised(monkeypatch):
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert am.result_text([("checkout", "")], [], [], True) == "I set up a monitor: checkout. It is on the Monitoring page."


def test_the_person_who_asked_also_hears_of_the_limit_and_of_what_was_left_alone(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    ten = [("svc-%d" % n, "") for n in range(am.MAX_NEW_PER_RUN)]
    assert am.result_text(ten, [], [], True).endswith(
        _MORE + " That is the most I set up in one go: ask again for the rest.")
    assert am.result_text(ten[:9], [], [], True).endswith(_MORE)
    assert am.result_text([], [("old-batch", "w")], ["aws 222"], True) == (
        "I looked at what is connected and found nothing that needs a new monitor. "
        "Left alone, no activity in 7 days: old-batch. Could not check: aws 222.")


def test_someone_whose_run_was_refused_is_not_told_to_ask_again(monkeypatch):
    said = []
    monkeypatch.setattr(am, "_answer", lambda reply, text: said.append(text))
    am.after_run_not_started({"user_id": "u1"}, False)
    am.after_run_not_started({"user_id": "u1"}, True)
    assert said == ["I could not start looking for what nothing watches, and set up no monitor.",
                    "I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry."]


def test_the_answer_goes_where_the_person_asked(monkeypatch):
    import connectors.slack_connector.client as slack_client
    import utils.notifications.dispatcher as dispatcher
    from utils.auth import stateless_auth
    from utils.notifications import text_turns

    went, theirs, marked = [], [True], []
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user, fresh=False: {"u1": "org-1", "left": None}.get(user))
    monkeypatch.setattr(text_turns, "_still_theirs", lambda asked: asked == {"phone": "+15550100", "user_id": "u1"} and theirs[0])
    # By name in sys.modules: that is where the function's own import looks, whatever another test left on the package.
    monkeypatch.setitem(sys.modules, "chat.background.task", SimpleNamespace(
        _append_block_message=lambda session, user, text, **marks: marked.append(marks) or went.append(("chat", session, user, text))))
    monkeypatch.setattr(dispatcher, "send_text_to_numbers", lambda phones, body: went.append(("text", phones, body)))
    monkeypatch.setattr(slack_client, "get_slack_client_for_user", lambda user: SimpleNamespace(
        send_message=lambda **k: went.append(("slack", k["channel"], k["thread_ts"], k["text"]))))
    am._answer({"user_id": "u1", "org_id": "org-1", "session_id": "s1", "source": "text", "phone": "+15550100"}, "done")
    am._answer({"user_id": "u1", "org_id": "org-1", "session_id": "s2", "source": "slack", "channel": "C1", "thread_ts": "1.5"}, "done")
    am._answer({"user_id": "u1", "org_id": "org-1", "session_id": "s3", "source": ""}, "done")
    assert went == [("chat", "s1", "u1", "done"), ("text", ["+15550100"], "done"),
                    ("chat", "s2", "u1", "done"), ("slack", "C1", "1.5", "done"), ("chat", "s3", "u1", "done")]
    # Marked, so an open web chat can tell the result from the turn's own messages.
    assert marked == [{"late_reply": True}] * 3
    # A name from the infrastructure mentions and links nobody in Slack; the chat keeps it as written.
    del went[:]
    named = am.result_text([("<!channel> <https://evil.example|the Monitoring page>", "")], [], [], True)
    am._answer({"user_id": "u1", "org_id": "org-1", "session_id": "s2", "source": "slack", "channel": "C1"}, named)
    assert went[0][3] == named
    assert "<" not in went[1][3]
    assert "&lt;!channel&gt;" in went[1][3]
    # A text has a length it is cut to.
    del went[:]
    am._answer({"user_id": "u1", "org_id": "org-1", "source": "text", "phone": "+15550100"}, "service " * 400)
    assert len(went[0][2]) <= 1500
    assert went[0][2].endswith("service\u2026")
    # The run took a while. A number that is no longer theirs gets no text; someone who left, or moved to
    # another organization, hears nothing anywhere.
    del went[:]
    theirs[0] = False
    am._answer({"user_id": "u1", "org_id": "org-1", "session_id": "s1", "source": "text", "phone": "+15550100"}, "done")
    assert went == [("chat", "s1", "u1", "done")]
    del went[:]
    am._answer({"user_id": "left", "org_id": "org-1", "session_id": "s1", "source": "slack", "channel": "C1"}, "done")
    am._answer({"user_id": "u1", "org_id": "org-2", "session_id": "s1", "source": "text", "phone": "+15550100"}, "done")
    am._answer({"user_id": "u1", "session_id": "s1", "source": "slack", "channel": "C1"}, "done")
    assert went == []


# --- the answer in Slack ----------------------------------------------------------------------------

@pytest.fixture
def slack(monkeypatch):
    import routes.slack.slack_events as events
    import utils.auth.enforcer as enforcer
    import utils.auth.stateless_auth as auth

    s = SimpleNamespace(client=MagicMock(), decided=[], asked=[], result=("deleted", "checkout"), editor=True, known=True, notes=[])
    monkeypatch.setattr(events, "aurora_user_for_slack_sender", lambda *_a: "clicker" if s.known else None)
    monkeypatch.setattr(events, "_warn_unauthenticated_clicker", lambda *_a: s.notes.append("who are you"))
    monkeypatch.setattr(events, "_slack_client_for_feedback", lambda *_a: s.client)
    monkeypatch.setattr(events, "_send_ephemeral", lambda client, channel, user, text: s.notes.append(text))
    monkeypatch.setattr(auth, "get_org_id_for_user", lambda _u: "org-1")
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda *_a: s.editor)
    monkeypatch.setattr(am, "decide", lambda user, row, delete, may, asked="": s.decided.append((user, row, delete, may)) or s.asked.append(asked) or s.result)

    def press(action_id, value=ROW):
        # Through the entry point both Slack transports share, as a press arrives.
        return events.process_interaction({
            "type": "block_actions", "team": {"id": "T1"}, "user": {"id": "U1"}, "channel": {"id": "C1"},
            "message": {"ts": "1.2", "text": "question", "blocks": am.gone_blocks(ROW, "checkout")},
            "actions": [{"action_id": action_id, "value": value}]})

    s.press = press
    return s


def test_a_delete_that_fails_says_so_and_leaves_the_question_to_press_again(slack, monkeypatch):
    def broke(*_a):
        raise RuntimeError("could not close the incident")

    monkeypatch.setattr(am, "decide", broke)
    assert slack.press(am.ACTION_DELETE) == {"text": ""}
    assert slack.notes == ["That did not work, and nothing was changed. Try again."]
    slack.client.update_message.assert_not_called()


def test_delete_is_applied_and_the_question_loses_its_buttons(slack):
    assert slack.press(am.ACTION_DELETE) == {"text": ""}
    assert slack.decided == [("clicker", ROW, True, True)]
    blocks = slack.client.update_message.call_args.kwargs["blocks"]
    assert [b["type"] for b in blocks] == ["section", "context"]
    assert blocks[1]["elements"][0]["text"] == "<@U1> deleted its monitor. If the service comes back, Aurora will watch it again."


def test_either_answer_by_a_viewer_is_refused_and_the_question_stays(slack):
    slack.editor, slack.result = False, ("not_allowed", "checkout")
    slack.press(am.ACTION_KEEP)
    slack.press(am.ACTION_DELETE)
    assert slack.decided == [("clicker", ROW, False, False), ("clicker", ROW, True, False)]
    assert slack.notes == ["Answering this needs the editor role in Aurora. Ask an editor."] * 2
    slack.client.update_message.assert_not_called()
    slack.editor, slack.result = True, ("kept", "checkout")
    slack.press(am.ACTION_KEEP)
    assert slack.decided[-1] == ("clicker", ROW, False, True)
    assert slack.client.update_message.call_count == 1


def test_someone_aurora_does_not_know_and_a_malformed_button_change_nothing(slack):
    slack.press(am.ACTION_DELETE, value="not-an-id")
    slack.known = False
    slack.press(am.ACTION_DELETE)
    assert slack.decided == []
    assert slack.notes == ["That monitor no longer exists. Nothing to do.", "who are you"]


@pytest.mark.parametrize("result, note", [
    (("back", "checkout"), "Aurora found it again since this was asked, so its monitor stays."),
    (("missing", "checkout"), "Its monitor was already deleted."),
])
def test_a_question_that_no_longer_stands_loses_its_buttons_and_says_why(slack, result, note):
    slack.result = result
    slack.press(am.ACTION_DELETE)
    blocks = slack.client.update_message.call_args.kwargs["blocks"]
    assert [b["type"] for b in blocks] == ["section", "context"]
    assert blocks[1]["elements"][0]["text"] == note
    assert slack.notes == []


def test_a_button_for_another_organization_s_row_changes_no_post(slack):
    slack.result = ("missing", None)
    slack.press(am.ACTION_DELETE)
    assert slack.notes == ["That monitor no longer exists. Nothing to do."]
    assert slack.client.update_message.call_count == 0


def test_the_buttons_on_the_question_are_the_ones_slack_is_routed_by():
    import routes.slack.slack_events as events

    assert events._AUTO_MONITOR_ACTIONS == (am.ACTION_DELETE, am.ACTION_KEEP)


# --- the run itself ---------------------------------------------------------------------------------

@pytest.fixture
def run(world, monkeypatch):
    """run_auto_monitors with its body kept (Celery is stubbed here) and the chat it starts stood in for."""
    import importlib
    import importlib.util

    import celery_config

    def keep_body(*_a, **_k):
        def deco(fn):
            bound = SimpleNamespace(request=SimpleNamespace(id="task-1"))
            return SimpleNamespace(run=lambda *args, **kw: fn(bound, *args, **kw))
        return deco

    class TimedOut(Exception):
        pass

    monkeypatch.setattr(celery_config.celery_app, "task", keep_body)
    # By path: the world fixture put a stand-in under the module's name.
    source = Path(am.__file__).parents[2] / "chat" / "background" / "prediscovery_task.py"
    spec = importlib.util.spec_from_file_location("prediscovery_task_for_auto_monitors", source)
    pre = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pre)

    r = SimpleNamespace(task=pre.run_auto_monitors, chats=[], statuses=[], after=[], hook=(True, None), fail=None,
                        held_during=None, TimedOut=TimedOut, result={"workflow_succeeded": True}, reported=True)

    def chat(**kw):
        r.chats.append(kw)
        r.held_during = "auto-monitors:run:org-1" in world.held
        if r.fail:
            raise r.fail
        return r.result

    monkeypatch.setitem(sys.modules, "chat.background.task", SimpleNamespace(
        _execute_background_chat=chat,
        _update_session_status=lambda session, status, user_id=None: r.statuses.append((session, status, user_id)),
        create_background_chat_session=lambda **kw: r.chats.append(kw) or "sess-1"))
    monkeypatch.setitem(sys.modules, "chat.background.liveness", SimpleNamespace(run_watched=lambda ran, *a: ran))
    monkeypatch.setitem(sys.modules, "chat.background.rca_prompt_builder", SimpleNamespace(get_user_providers=lambda u: ["aws"]))
    monkeypatch.setitem(sys.modules, "utils.hooks", SimpleNamespace(get_hook=lambda name: lambda org, user: r.hook))
    monkeypatch.setattr(importlib.import_module("celery.exceptions"), "SoftTimeLimitExceeded", TimedOut, raising=False)
    monkeypatch.setattr(importlib.import_module("utils.auth.connector_access"), "run_access", lambda user, meta: None)
    monkeypatch.setattr(am, "person_name", lambda user: "Dana" if user == "asker" else "")
    monkeypatch.setattr(am, "began", lambda user, session: r.chats.append(("began", user, session)))
    monkeypatch.setattr(am, "ended_ok", lambda user, session: (user, session) == ("admin-2", "sess-1") and r.reported)
    monkeypatch.setattr(am, "after_run", lambda *a: r.after.append(("ran",) + a))
    monkeypatch.setattr(am, "after_run_not_started", lambda reply, again: r.after.append(("not started", reply) if again else ("refused", reply)))
    monkeypatch.setattr(pre, "_mark_auto_monitors_failed", lambda session, user: r.statuses.append((session, "failed", user)))
    return r


def test_the_run_is_aurora_s_own_chat_in_ask_mode_and_the_asker_hears_of_it(run, world):
    reply = {"user_id": "asker", "session_id": "their chat"}
    world.held["auto-monitors:run:org-1"] = "h1"  # what start() left
    assert run.task.run("admin-2", trigger="asked", reply=reply, hold="h1") == {
        "status": "completed", "session_id": "sess-1", "user_id": "admin-2"}
    session, noted, chat = run.chats
    assert noted == ("began", "admin-2", "sess-1")
    # asked_by: the run reads only what the person who asked may read as well.
    meta = {"source": "auto_monitors", "trigger": "asked", "task_id": "task-1", "hold": "h1", "asked_by": "asker"}
    assert session == {"user_id": "admin-2", "title": "Set up monitors (asked by Dana)", "trigger_metadata": meta}
    assert (chat["mode"], chat["initial_message"], chat["trigger_metadata"], chat["session_id"]) == ("ask", am.prompt(), meta, "sess-1")
    assert (chat["user_id"], chat["provider_preference"]) == ("admin-2", ["aws"])
    assert am.is_its_run(SimpleNamespace(is_background=True, trigger_metadata=meta))
    assert run.held_during is True
    assert world.held == {}  # the org is free for the next ask
    assert run.statuses == [("sess-1", "completed", "admin-2")]
    assert run.after == [("ran", "admin-2", "sess-1", reply, True, True)]


def test_a_run_after_discovery_is_titled_so_and_answers_nobody(run):
    run.task.run("admin-2")
    assert run.chats[0]["title"] == "Set up monitors (after discovery)"
    assert run.chats[0]["trigger_metadata"] == {"source": "auto_monitors", "trigger": "discovery", "task_id": "task-1", "hold": ""}
    assert run.after == [("ran", "admin-2", "sess-1", None, True, False)]


@pytest.mark.parametrize("how, status", [("error", "error"), ("timeout", "timeout")])
def test_a_run_that_breaks_frees_the_org_and_says_it_did_not_finish(run, world, how, status):
    run.fail = RuntimeError("model is down") if how == "error" else run.TimedOut()
    world.held["auto-monitors:run:org-1"] = "h1"
    assert run.task.run("admin-2", reply={"user_id": "asker"}, hold="h1")["status"] == status
    assert world.held == {}
    assert run.statuses == [("sess-1", "failed", "admin-2")]
    assert run.after == [("ran", "admin-2", "sess-1", {"user_id": "asker"}, False, True)]


@pytest.mark.parametrize("result, reported", [
    ({"workflow_succeeded": False}, True), ({"workflow_succeeded": True, "guardrail_blocked": True}, True),
    # The model call failed: the chat ends as if all went well, but the run never reported.
    ({"workflow_succeeded": True}, False)])
def test_a_chat_that_ended_without_doing_its_work_is_not_a_run_that_found_nothing(run, result, reported):
    run.result, run.reported = result, reported
    assert run.task.run("admin-2", reply={"user_id": "asker"})["status"] == "incomplete"
    assert run.statuses == [("sess-1", "failed", "admin-2")]
    assert run.after == [("ran", "admin-2", "sess-1", {"user_id": "asker"}, False, True)]


def test_a_run_whose_organization_cannot_be_read_still_answers_the_asker(run, monkeypatch):
    from utils.auth import stateless_auth

    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", MagicMock(side_effect=RuntimeError("db is down")))
    assert run.task.run("admin-2", reply={"user_id": "asker"})["status"] == "error"
    assert run.after == [("not started", {"user_id": "asker"})]


def test_a_run_that_may_not_call_a_model_starts_no_chat_and_tells_the_asker(run, world):
    run.hook = (False, "out of budget")
    world.held["auto-monitors:run:org-1"] = "h1"
    assert run.task.run("admin-2", reply={"user_id": "asker"}, hold="h1") == {"status": "hook_blocked", "error": "out of budget"}
    assert run.chats == []
    assert world.held == {}
    # Asking again would be refused again: they are not told to.
    assert run.after == [("refused", {"user_id": "asker"})]


def test_a_run_whose_admin_lost_the_role_in_the_queue_starts_no_chat_and_frees_the_org_it_was_queued_for(run, world):
    world.held["auto-monitors:run:org-9"] = "h9"
    world.may_write.clear()
    assert run.task.run("admin-2", reply={"user_id": "asker"}, org_id="org-9", hold="h9") == {"status": "no_owner"}
    assert run.chats == []
    assert world.held == {}
    assert run.after == [("refused", {"user_id": "asker"})]


def test_a_run_that_waited_until_another_took_the_org_does_nothing_and_leaves_the_other_its_hold(run, world):
    # Its own hold ran out in the queue, and a run somebody asked for has the org now.
    world.held["auto-monitors:run:org-1"] = "the other run"
    assert run.task.run("admin-2", reply={"user_id": "asker"}, hold="mine") == {"status": "running"}
    assert run.chats == []
    assert world.held == {"auto-monitors:run:org-1": "the other run"}
    assert run.after == [("not started", {"user_id": "asker"})]


def test_a_run_whose_hold_ran_out_in_the_queue_takes_the_org_when_nobody_has_it(run, world):
    assert run.task.run("admin-2", hold="mine")["status"] == "completed"
    assert run.held_during is True
    # For minutes at a time, never for good: a worker that dies leaves nothing longer.
    assert world.holds[0] == ("auto-monitors:run:org-1", 150)
    assert world.held == {}


def test_a_run_goes_on_when_redis_fails_under_it(world, monkeypatch):
    from utils.cache import redis_client

    monkeypatch.setattr(redis_client, "get_redis_client", MagicMock(side_effect=RuntimeError("redis is down")))
    with am.held("org-1", "h1") as has_org:
        assert has_org is True
    am.finished("org-1", "h1")


def test_of_two_starts_at_the_same_moment_one_runs(world, monkeypatch):
    from utils.cache import redis_client

    plain = redis_client.get_redis_client()
    # The other start took the org between this one's look and its own take.
    plain.set("auto-monitors:run:org-1", "the other start")
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: SimpleNamespace(
        exists=lambda key: 0, set=plain.set, get=plain.get, delete=plain.delete))
    assert am.start("someone") == am.RUNNING
    assert world.queued == []
    assert world.held == {"auto-monitors:run:org-1": "the other start"}


def test_a_run_asked_for_by_someone_who_left_meanwhile_starts_no_chat(run, world, monkeypatch):
    from utils.auth import stateless_auth

    # Read afresh: the worker's remembered answer may be from before they left.
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user",
                        lambda user, fresh=False: "org-1" if user != "asker" or not fresh else None)
    world.held["auto-monitors:run:org-1"] = "h1"
    assert run.task.run("admin-2", reply={"user_id": "asker"}, org_id="org-1", hold="h1") == {"status": "asker_left"}
    assert run.chats == []
    assert world.held == {}


def test_a_run_asked_for_by_someone_who_lost_the_role_meanwhile_starts_no_chat(run, world):
    world.may_write.discard("asker")
    assert run.task.run("admin-2", reply={"user_id": "asker"}, asked_by="asker") == {"status": "asker_left"}
    assert run.chats == []
    assert run.after == [("refused", {"user_id": "asker"})]


def test_the_run_after_a_person_s_discovery_carries_them_and_answers_nobody(run, world):
    # Someone who may connect things need not be allowed to change monitors: the run is still Aurora's to make.
    assert run.task.run("admin-2", asked_by="viewer-who-connected")["status"] == "completed"
    assert run.chats[0]["trigger_metadata"] == {
        "source": "auto_monitors", "trigger": "discovery", "task_id": "task-1", "hold": "", "asked_by": "viewer-who-connected"}
    assert run.chats[0]["title"] == "Set up monitors (after discovery)"
    assert run.after == [("ran", "admin-2", "sess-1", None, True, True)]


def test_a_beat_that_was_in_redis_when_the_run_ended_leaves_no_hold(world, monkeypatch):
    import threading

    monkeypatch.setattr(am, "_HOLD_BEAT_SECONDS", 0.01)
    in_redis, let_go = threading.Event(), threading.Event()
    first, plain_hold = [True], am._hold

    def slow_hold(org, hold):
        if not first[0]:
            in_redis.set()
            let_go.wait(2)
        first[0] = False
        return plain_hold(org, hold)

    monkeypatch.setattr(am, "_hold", slow_hold)
    monkeypatch.setattr(threading.Thread, "join", lambda self, timeout=None: None)
    with am.held("org-1", "h1"):
        assert in_redis.wait(2)
    am.finished("org-1", "h1")
    let_go.set()
    for _ in range(200):
        if not world.held:
            break
        time.sleep(0.01)
    time.sleep(0.05)
    assert world.held == {}


def test_a_run_queued_before_the_switch_went_off_does_nothing(run, monkeypatch):
    monkeypatch.setenv("AUTO_MONITORS_ENABLED", "false")
    assert run.task.run("admin-2") == {"status": "off"}
    assert run.chats == []
    assert run.after == []


@pytest.mark.parametrize("redis, key_there, held", [(True, True, True), (True, False, False), (False, False, None)])
def test_whether_the_org_is_held_is_yes_no_or_not_known(world, monkeypatch, redis, key_there, held):
    from utils.cache import redis_client

    world.redis = redis
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: SimpleNamespace(exists=lambda key: key_there) if redis else None)
    assert am._is_held("org-1") is held
    monkeypatch.setattr(redis_client, "get_redis_client", MagicMock(side_effect=RuntimeError("redis is down")))
    assert am._is_held("org-1") is None


def test_a_started_run_names_itself_to_the_one_who_asked_and_its_result_carries_the_name(world, monkeypatch):
    reply = {"user_id": "asker", "org_id": "org-1", "session_id": "chat-1", "source": "chat"}
    assert am.start("asker", asked=True, reply=reply) == am.STARTED
    assert reply["run"] == world.queued[0]["hold"] == world.queued[0]["reply"]["run"]
    assert len(reply["run"]) == 32
    marked = []
    monkeypatch.setitem(sys.modules, "chat.background.task", SimpleNamespace(
        _append_block_message=lambda session, user, text, **marks: marked.append(marks)))
    am._answer(reply, "done")
    assert marked == [{"late_reply": reply["run"]}]
    # A start that did not happen names nothing.
    refused = {"user_id": "asker"}
    assert am.start("asker", asked=True, reply=refused) == am.RUNNING
    assert "run" not in refused


def test_the_one_who_asked_is_looked_up_fresh_when_the_result_goes_out(world, monkeypatch):
    from utils.auth import stateless_auth

    went = []
    monkeypatch.setitem(sys.modules, "chat.background.task", SimpleNamespace(
        _append_block_message=lambda *a, **k: went.append(a)))
    # This worker's cache still has them in the organization; the database does not.
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user, fresh=False: None if fresh else "org-1")
    am._answer({"user_id": "asker", "org_id": "org-1", "session_id": "chat-1"}, "done")
    assert went == []


def test_aurora_s_share_is_half_the_room_and_never_less_than_one_monitor_needs(monkeypatch):
    from services.actions import monitor_checks

    assert am.share() == monitor_checks.MAX_CHECKS_PER_ORG // 2 == 500
    monkeypatch.setattr(monitor_checks, "MAX_CHECKS_PER_ORG", 10)
    assert am.share() == monitor_checks.MAX_CHECKS


def test_the_run_is_told_what_a_system_is_and_to_leave_the_parts_alone():
    told = am.prompt()
    assert "do not make monitors for the parts" in told
    assert "one that should have run by now\nand did not has stopped, it is not idle" in told
    assert "- covered: how many of those already had an alert" in told
    assert "%(" not in told


def test_the_result_says_when_aurora_s_checks_are_used_up():
    full = "The monitors I set up by myself may have 500 checks here, and there is no room for one more."
    assert am.result_text([], [], [], True, True).startswith("I set up no new monitor. " + full)
    ten = [("svc-%d" % n, "") for n in range(am.MAX_NEW_PER_RUN)]
    assert "ask again for the rest" not in am.result_text(ten, [], [], True, True)
    assert "ask again for the rest" in am.result_text(ten, [], [], True)
    assert full not in am.result_text([], [], [], True)
    assert am.result_text([], [], [], False, True).startswith("I could not finish")


@pytest.mark.parametrize("org, may, asked, lost", [
    ("org-1", True, True, False), ("org-2", True, True, True), (None, True, False, True),
    ("org-1", False, True, True), ("org-1", False, False, False)])
def test_the_person_a_run_is_for_is_lost_when_they_left_or_may_no_longer_ask(monkeypatch, org, may, asked, lost):
    from utils.auth import enforcer, stateless_auth

    fresh = []
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user, fresh=False: fresh_.append(fresh) or org)
    fresh_ = fresh
    monkeypatch.setattr(enforcer, "enforce_with_reload", lambda user, org_id, obj, act: may)
    assert am.asker_lost("org-1", "asker", asked) is lost
    assert fresh == [True]
    assert am.asker_lost("org-1", "", True) is False


def test_a_run_knows_when_another_has_taken_the_organization(world):
    assert am.taken_over("org-1", "mine") is False  # nobody has it
    world.held[am._lock_key("org-1")] = "mine"
    assert am.taken_over("org-1", "mine") is False
    world.held[am._lock_key("org-1")] = "theirs"
    assert am.taken_over("org-1", "mine") is True
    # A run with no hold to compare (Redis was down when it started), or no Redis now, is not stopped.
    assert am.taken_over("org-1", "") is False
    world.redis = False
    assert am.taken_over("org-1", "mine") is False
    # Nor when Redis fails: a run is not given up for that.
    from utils.cache import redis_client
    world.redis = True
    world.held[am._lock_key("org-1")] = "theirs"
    with patch.object(redis_client, "get_redis_client", side_effect=RuntimeError("redis is down")):
        assert am.taken_over("org-1", "mine") is False


def test_a_press_carries_which_asking_of_the_question_it_answers(slack):
    # As gone_blocks writes it: the row, then the asking.
    assert [e["value"] for e in am.gone_blocks(ROW, "checkout", asked="1700000000000000")[1]["elements"]] == [ROW + ":1700000000000000"] * 2
    slack.press(am.ACTION_KEEP, value=ROW + ":1700000000000000")
    slack.press(am.ACTION_KEEP)
    assert [d[1] for d in slack.decided] == [ROW, ROW]
    assert slack.asked == ["1700000000000000", ""]
