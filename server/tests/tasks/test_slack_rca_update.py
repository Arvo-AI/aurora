"""A follow-up that changes an RCA's root cause or fix gets the RCA posted again in
the incident's own Slack channel, and the first post survives a follow-up."""
import json
from unittest.mock import MagicMock

import pytest

from tasks import slack_source_reply as worker
from tests.tasks.slack_channel_fakes import CHANNEL, OPENING_POST
from utils.notifications import rca_change
from utils.notifications.slack_notification_service import build_source_rca_reply

FIRST_POST = "1900.000001"
POSTED = "The feed lost its upstream connection."
REWRITTEN = "The feed's TLS certificate expired. Renew it on feed-gateway."
CHANGE = {"line": "The cause is an expired certificate, not a lost connection.",
          "root_cause": "The feed's TLS certificate expired.", "fix": "Renew it on feed-gateway (not yet applied)."}
FIRST_TARGET = {"team": "T", "channel": CHANNEL, "own": True, "ts": OPENING_POST}


@pytest.fixture
def judged(monkeypatch):
    """The model's answer on what the rewritten report changes."""
    describe = MagicMock(return_value=CHANGE)
    monkeypatch.setattr(worker.rca_change, "describe", describe)
    return describe


@pytest.fixture
def followed_up(incident, slack, judged):
    """An incident whose RCA was posted and pinned, and then rewritten by a follow-up."""
    incident.data["aurora_summary"] = REWRITTEN
    slack.pins.append((CHANNEL, FIRST_POST))
    return incident


def _update(incident, state=None, target=FIRST_TARGET, posted=POSTED, touched=True):
    """One delivery attempt. Returns what it leaves on the incident."""
    incident.cur.fetchone.side_effect = [
        (True,), (FIRST_POST, target, posted, state or {}, touched, incident.data["aurora_summary"]),
    ]
    incident.cur.fetchall.return_value = []
    worker._deliver_rca_update("user", incident.data["incident_id"])
    statement, params = incident.cur.execute.call_args.args
    assert statement.startswith("UPDATE incidents SET slack_rca_update=")
    state_json, recorded, retries, delay, _, read, _, _, _ = params
    return {"state": json.loads(state_json) if state_json else None, "recorded": recorded,
            "delay": delay if retries else None, "read": read}


# --- the update -----------------------------------------------------------------------

def test_changed_rca_is_posted_again_saying_what_changed_and_the_pin_moves(followed_up, slack, judged):
    left = _update(followed_up)
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert post["thread_ts"] == OPENING_POST  # Reply in thread is on by default
    # Short: what changed, the finding as it is now, and a link. Not the whole report again.
    heading, finding, link = post["blocks"]
    assert heading["text"]["text"] == f"*Updated RCA* · Odds feed down\n*What changed:* {CHANGE['line']}"
    assert finding["text"]["text"] == (f"*Root cause:* {CHANGE['root_cause']}\n*Fix:* {CHANGE['fix']}")
    assert "Read the full updated report" in link["elements"][0]["text"]
    assert REWRITTEN not in json.dumps(post["blocks"])
    assert post["text"] == "Updated RCA: Odds feed down"
    judged.assert_called_once_with("user", "org", POSTED, REWRITTEN)
    assert slack.pins == [(CHANNEL, "2000.000001")]
    assert left == {"state": {"count": 1, "ts": "2000.000001", "pinned": "2000.000001"}, "recorded": REWRITTEN,
                    "delay": None, "read": REWRITTEN}


def test_update_is_a_post_of_its_own_and_not_the_first_post_again(followed_up, slack):
    _update(followed_up)
    _update(followed_up, state={"count": 1, "ts": "2000.000001", "pinned": "2000.000001"})
    first = worker._delivery_id(followed_up.data["incident_id"])
    ids = [post["client_msg_id"] for post in slack.posts]
    assert len({first, *ids}) == 3


def test_with_reply_in_thread_off_the_update_is_a_channel_message(followed_up, slack):
    followed_up.settings["slack_rca_reply_in_thread"] = False
    _update(followed_up)
    assert "thread_ts" not in slack.posts[0]
    assert slack.pins == [(CHANNEL, "2000.000001")]


def test_second_update_takes_the_pin_from_the_first_update(followed_up, slack):
    slack.pins[:] = [(CHANNEL, "1950.000001")]
    left = _update(followed_up, state={"count": 1, "ts": "1950.000001", "pinned": "1950.000001"})
    assert slack.pins == [(CHANNEL, "2000.000001")]
    assert left["state"] == {"count": 2, "ts": "2000.000001", "pinned": "2000.000001"}


def test_with_pinning_off_no_pin_is_touched(followed_up, slack):
    followed_up.settings["slack_rca_pin_in_incident_channel"] = False
    _update(followed_up)
    assert len(slack.posts) == 1
    assert slack.pins == [(CHANNEL, FIRST_POST)]


def test_earlier_rca_stays_pinned_when_the_new_one_cannot_be(followed_up, slack):
    slack.pin_error = "too_many_pins"
    _update(followed_up)
    assert len(slack.posts) == 1
    assert slack.pins == [(CHANNEL, FIRST_POST)]


def test_pin_moves_from_the_last_rca_that_was_pinned_not_the_last_one_posted(followed_up, slack):
    slack.pin_error = "too_many_pins"
    left = _update(followed_up)  # posted, not pinned: the first RCA keeps the pin
    assert left["state"] == {"count": 1, "ts": "2000.000001"}

    slack.pin_error = None
    slack.posts.clear()
    followed_up.data["aurora_summary"] = REWRITTEN + " Restart the gateway after."
    left = _update(followed_up, state=left["state"], posted=REWRITTEN)
    [pin] = slack.pins
    assert pin != (CHANNEL, FIRST_POST)
    assert left["state"]["pinned"] == left["state"]["ts"] == pin[1]


def test_earlier_rca_someone_unpinned_does_not_stop_the_update(followed_up, slack):
    slack.pins.clear()
    left = _update(followed_up)
    assert slack.pins == [(CHANNEL, "2000.000001")]
    assert left["delay"] is None
    assert "still_pinned" not in left["state"]  # asking Slack again would change nothing


def test_pin_slack_could_not_take_off_goes_with_the_next_update(followed_up, slack):
    slack.unpin_error = "internal_error"
    left = _update(followed_up)
    assert slack.pins == [(CHANNEL, FIRST_POST), (CHANNEL, "2000.000001")]
    assert left["state"]["still_pinned"] == [FIRST_POST]
    assert left["delay"] is None  # the update is posted and pinned: not an attempt to repeat

    slack.unpin_error = None
    followed_up.data["aurora_summary"] = REWRITTEN + " Restart the gateway after."
    left = _update(followed_up, state=left["state"], posted=REWRITTEN)
    assert slack.pins == [(CHANNEL, "2000.000002")]
    assert left["state"] == {"count": 2, "ts": "2000.000002", "pinned": "2000.000002"}


def test_pins_that_keep_failing_are_remembered_only_so_far(followed_up, slack):
    slack.unpin_error = "internal_error"
    earlier = [f"19{n}0.000001" for n in range(worker._MAX_STALE_PINS + 2)]
    left = _update(followed_up, state={"count": 9, "ts": "1999.000001", "pinned": "1999.000001",
                                       "still_pinned": earlier})
    assert left["state"]["still_pinned"] == [*earlier, "1999.000001"][-worker._MAX_STALE_PINS:]


# --- staying quiet --------------------------------------------------------------------

def test_same_root_cause_and_fix_in_other_words_posts_nothing(followed_up, slack, judged):
    judged.return_value = None
    left = _update(followed_up)
    assert slack.posts == []
    assert slack.pins == [(CHANNEL, FIRST_POST)]
    # Still compared with what Slack has: the report is not recorded as posted.
    assert left == {"state": None, "recorded": None, "delay": None, "read": REWRITTEN}


def test_another_follow_up_still_running_is_waited_for(followed_up, slack, judged):
    followed_up.data["aurora_status"] = "summarizing"
    left = _update(followed_up)
    assert slack.posts == []
    judged.assert_not_called()
    assert left["delay"] == 60


def test_a_run_that_died_mid_follow_up_is_not_waited_for(followed_up, slack):
    followed_up.data["aurora_status"] = "summarizing"
    left = _update(followed_up, touched=False)
    assert slack.posts == []
    assert left["delay"] is None


@pytest.mark.parametrize("change", [
    {"unfinished_reason": "time_limit"}, {"aurora_status": "error"}, {"aurora_summary": ""},
])
def test_unfinished_or_failed_reports_are_not_posted(followed_up, slack, judged, change):
    followed_up.data.update(change)
    assert _update(followed_up)["delay"] is None
    assert slack.posts == []
    judged.assert_not_called()


@pytest.mark.parametrize("off", ["slack_investigation_complete_notifications", "slack_incidentio_rca_replies"])
def test_rca_posts_turned_off_since_the_first_post_stop_the_update(followed_up, slack, judged, off):
    followed_up.settings[off] = False
    assert _update(followed_up)["delay"] is None
    assert slack.posts == []
    judged.assert_not_called()


def test_rca_posted_under_an_alert_in_a_shared_channel_gets_no_update(followed_up, slack, judged):
    _update(followed_up, target={"team": "T", "channel": "C0ALERTS", "ts": "1500.000000"})
    assert slack.posts == []
    judged.assert_not_called()


def test_no_update_once_aurora_left_the_channel_or_the_workspace_changed(followed_up, slack):
    slack.member = False
    assert _update(followed_up)["delay"] is None
    slack.member = True
    assert _update(followed_up, target=dict(FIRST_TARGET, team="T-OTHER"))["delay"] is None
    assert slack.posts == []


# --- failures -------------------------------------------------------------------------

def test_model_that_gives_no_verdict_is_asked_again_and_nothing_is_posted_meanwhile(followed_up, slack, judged):
    judged.side_effect = ValueError("No verdict on the RCA change")
    left = _update(followed_up)
    assert slack.posts == []
    assert left["delay"] == 30
    assert left["state"] == {"pending": {"errors": 1}}

    judged.side_effect = None
    left = _update(followed_up, state=left["state"])
    assert len(slack.posts) == 1
    assert left["state"] == {"count": 1, "ts": "2000.000001", "pinned": "2000.000001"}


def test_comparison_the_org_may_not_make_now_keeps_the_update_due(followed_up, slack, judged):
    """A usage limit is not a verdict: taken for "no change", the update was dropped."""
    judged.side_effect = rca_change.Refused()
    left = _update(followed_up)
    assert slack.posts == []
    assert left["delay"] == worker._REFUSED_WAIT
    assert left["state"] == {"pending": {"refused": 1}}
    assert left["recorded"] is None

    judged.side_effect = None
    left = _update(followed_up, state=left["state"])
    assert len(slack.posts) == 1
    assert left["state"] == {"count": 1, "ts": "2000.000001", "pinned": "2000.000001"}


def test_refused_comparison_is_not_asked_about_for_ever(followed_up, slack, judged):
    judged.side_effect = rca_change.Refused()
    left = _update(followed_up, state={"pending": {"refused": worker._MAX_REFUSALS - 1}})
    assert slack.posts == []
    assert left == {"state": None, "recorded": None, "delay": None, "read": REWRITTEN}


def test_update_gives_up_after_its_errors_and_keeps_what_was_posted_before(followed_up, slack, judged):
    judged.side_effect = ValueError("No verdict on the RCA change")
    earlier = {"count": 1, "ts": "1950.000001", "pending": {"errors": worker.MAX_DELIVERY_ERRORS - 1}}
    left = _update(followed_up, state=earlier)
    assert left == {"state": {"count": 1, "ts": "1950.000001"}, "recorded": None, "delay": None,
                    "read": REWRITTEN}


def test_update_slack_kept_after_a_lost_response_is_found_and_not_posted_twice(followed_up, slack, judged):
    slack.lose_response = True
    left = _update(followed_up)
    assert left["delay"] == 30
    assert left["recorded"] is None

    left = _update(followed_up, state=left["state"])
    assert len(slack.posts) == 1
    judged.assert_called_once()  # the retry has the first attempt's answer
    assert slack.pins == [(CHANNEL, "2000.000001")]
    assert left == {"state": {"count": 1, "ts": "2000.000001", "pinned": "2000.000001"}, "recorded": REWRITTEN,
                    "delay": None, "read": REWRITTEN}


def test_report_rewritten_after_an_attempt_reached_slack_is_the_next_update(followed_up, slack, judged):
    slack.lose_response = True
    left = _update(followed_up)
    followed_up.data["aurora_summary"] = REWRITTEN + " Restart the gateway after."

    left = _update(followed_up, state=left["state"])
    assert len(slack.posts) == 1
    judged.assert_called_once()
    # Slack has the report of the first attempt: that one is on record as posted, and
    # the statement makes the update due again for a report that is no longer it.
    assert (left["recorded"], left["read"]) == (REWRITTEN, REWRITTEN)


def test_report_rewritten_before_anything_was_sent_is_judged_again(followed_up, slack, judged):
    judged.side_effect = ValueError("No verdict on the RCA change")
    left = _update(followed_up)
    later = REWRITTEN + " Restart the gateway after."
    followed_up.data["aurora_summary"] = later
    judged.side_effect = None

    left = _update(followed_up, state=left["state"])
    assert judged.call_count == 2
    assert left["recorded"] == later


# --- queueing -------------------------------------------------------------------------

def test_update_is_queued_once_for_a_burst_and_only_for_an_rca_whose_post_is_on_record(incident):
    worker.queue_rca_update("someone-else", incident.data["incident_id"])
    statement, params = incident.cur.execute.call_args.args
    assert params == (worker._UPDATE_BATCH_SECONDS, incident.data["incident_id"], "org")
    # Also queued while the next follow-up's report is being written: the delivery
    # waits for it, and this report is still owed should that one fail.
    for condition in ("slack_rca_update_due IS NULL", "slack_source_reply_ts IS NOT NULL",
                      "slack_rca_posted_summary IS NOT NULL", "rca_unfinished_reason IS NULL",
                      "aurora_status IN ('complete', 'summarizing')",
                      "aurora_summary IS DISTINCT FROM slack_rca_posted_summary"):
        assert condition in statement
    assert "user_id" not in statement  # a follow-up runs as whoever asked, not as the owner


# --- the first post -------------------------------------------------------------------

def _first(incident, touched=True, snapshot=None, target=None):
    incident.cur.fetchone.side_effect = [(True,), (0, 0, target, touched, snapshot)]
    incident.cur.fetchall.return_value = []
    worker._deliver_source_reply("user", incident.data["incident_id"])
    target, attempted, _, delay, reply, posted, _, _ = incident.cur.execute.call_args.args[1]
    _first.target = json.loads(target) if target else None
    return reply, attempted, delay, posted


def test_first_post_in_the_incident_channel_records_the_report_it_posted(incident, slack):
    reply, attempted, delay, posted = _first(incident)
    assert (reply, attempted, delay, posted) == ("2000.000001", 1, None, POSTED)


@pytest.mark.parametrize("status", ["running", "summarizing"])
def test_first_post_due_during_a_follow_up_stays_due_and_goes_out_once_after_it(incident, slack, status):
    incident.data["aurora_status"] = status
    reply, attempted, delay, posted = _first(incident)
    assert slack.posts == []
    # Still due, and none of its lookups spent.
    assert (reply, attempted, delay, posted) == (None, 0, 60, None)

    incident.data.update(aurora_status="complete", aurora_summary=REWRITTEN)
    reply, _, delay, posted = _first(incident)
    assert len(slack.posts) == 1
    assert (reply, delay, posted) == ("2000.000001", None, REWRITTEN)


def test_first_post_slack_kept_after_a_lost_response_stays_the_report_on_record(incident, slack):
    slack.lose_response = True
    reply, _, _, posted = _first(incident)
    assert (reply, posted) == (None, POSTED)  # kept with the failed attempt

    incident.data["aurora_summary"] = REWRITTEN  # a follow-up, before the retry
    reply, _, _, posted = _first(incident, snapshot=posted, target=_first.target)
    assert len(slack.posts) == 1
    assert (reply, posted) == ("2000.000001", POSTED)
    statement = incident.cur.execute.call_args.args[0]
    # The rewritten report is then due as an update.
    assert "aurora_summary IS DISTINCT FROM sent.report THEN clock_timestamp()" in statement


def test_first_post_is_also_queued_while_a_follow_up_rewrites_a_finished_report(incident):
    # An invitation to the channel that came during a follow-up found the incident
    # 'summarizing' and queued nothing, and nothing queued the first RCA afterwards.
    worker.queue_source_reply("user", incident.data["incident_id"], again=True)
    statement = incident.cur.execute.call_args.args[0]
    assert "aurora_status IN ('running', 'summarizing') AND EXISTS" in statement
    assert "event_type='rca_completed'" in statement
    assert "rca_unfinished_reason IS NULL" in statement


def test_first_post_is_not_kept_waiting_for_a_run_that_died(incident, slack):
    incident.data["aurora_status"] = "summarizing"
    reply, _, delay, _ = _first(incident, touched=False)
    assert (reply, delay) == (None, None)
    assert slack.posts == []


# --- what changed ---------------------------------------------------------------------

def test_update_text_from_the_model_cannot_inject_slack_markup(incident):
    injected = "now <!channel> & <https://evil.example|click>"
    data = dict(incident.data, rca_change={"line": injected, "root_cause": injected, "fix": injected})
    _, blocks = build_source_rca_reply(data)
    for block in blocks[:2]:
        text = block["text"]["text"]
        assert "<!channel>" not in text
        assert "<https://" not in text
        assert "&lt;!channel&gt; &amp;" in text


def test_update_without_a_root_cause_or_fix_says_so_and_leaves_the_fix_out(incident):
    data = dict(incident.data, rca_change={"line": "The certificate was ruled out.", "root_cause": "", "fix": ""})
    _, blocks = build_source_rca_reply(data)
    assert blocks[1]["text"]["text"] == "*Root cause:* Undetermined"


def _answer(root=("a lost upstream connection", "an expired certificate"), fix=("none", "renew the certificate"),
            root_changed=True, fix_changed=True, line="The cause is an expired certificate."):
    """What the model answers."""
    return rca_change._Verdict(
        first_root_cause=root[0], second_root_cause=root[1], first_fix=fix[0], second_fix=fix[1],
        root_cause_changed=root_changed, fix_changed=fix_changed, what_changed=line,
    )


def _described(monkeypatch, answer):
    """describe() of two reports, with a model that answers `answer`."""
    from unittest.mock import patch

    import utils.hooks
    monkeypatch.setattr(utils.hooks, "get_hook", lambda name: lambda org, user: (True, ""))
    llm = MagicMock()
    llm.with_structured_output.return_value.invoke.return_value = {"parsed": answer, "raw": None}
    with patch("chat.backend.agent.providers.create_chat_model", return_value=llm), \
            patch("chat.backend.agent.utils.llm_usage_tracker.LLMUsageTracker.track_llm_call"):
        return rca_change.describe("user", "org", POSTED, REWRITTEN)


def _changed(line, root_cause="an expired certificate", fix="renew the certificate"):
    return {"line": line, "root_cause": root_cause, "fix": fix}


@pytest.mark.parametrize("answer,expected", [
    pytest.param(_answer(), _changed("The cause is an expired certificate."), id="cause-and-fix"),
    pytest.param(_answer(fix_changed=False), _changed("The cause is an expired certificate."), id="cause-only"),
    pytest.param(_answer(root=("an expired certificate",) * 2, root_changed=False, line="The renewal is verified."),
                 _changed("The renewal is verified."), id="fix-only"),
    pytest.param(_answer(root_changed=False, fix_changed=False, line=""), None, id="neither"),
    pytest.param(_answer(root=("undetermined", "an expired certificate")),
                 _changed("The cause is an expired certificate."), id="a-cause-where-there-was-none"),
    pytest.param(_answer(root=("an expired certificate", "Undetermined."), fix=("renew it", "none"),
                         line="The certificate was ruled out."),
                 _changed("The certificate was ruled out.", root_cause="", fix=""), id="a-cause-withdrawn"),
    pytest.param(_answer(line="The cause is now the\n certificate."),
                 _changed("The cause is now the certificate."), id="multiline"),
    pytest.param(_answer(line="x" * 400), _changed("x" * 300 + "..."), id="long-line-cut"),
    pytest.param(_answer(line="The cause\x00 is the\ud800 certificate."),
                 _changed("The cause is the certificate."), id="what-jsonb-cannot-store"),
])
def test_verdict_is_read_from_the_models_answer(monkeypatch, answer, expected):
    assert _described(monkeypatch, answer) == expected


@pytest.mark.parametrize("root", [("undetermined", "Undetermined."), ("undetermined", ""), ("none", "unknown")])
def test_two_reports_without_a_root_cause_are_never_an_update(monkeypatch, root):
    # Seen in a real workspace: the model called other next steps a change, and said in
    # the same breath that the root cause was still undetermined.
    answer = _answer(root=root, line="Root cause is still undetermined, but other checks are suggested.")
    assert _described(monkeypatch, answer) is None


@pytest.mark.parametrize("answer", [
    pytest.param(None, id="no-answer-in-the-asked-form"),
    pytest.param(_answer(line=" "), id="changed-without-a-line"),
])
def test_answer_without_a_clear_verdict_is_an_error_never_a_guess(monkeypatch, answer):
    with pytest.raises(ValueError):
        _described(monkeypatch, answer)


def test_reports_that_differ_only_in_spacing_are_not_sent_to_the_model(monkeypatch):
    import utils.hooks
    monkeypatch.setattr(utils.hooks, "get_hook", lambda name: pytest.fail("no model call expected"))
    assert rca_change.describe("user", "org", "Same  report.\n", "Same report.") is None


def test_org_that_may_not_call_the_model_is_refused_not_told_nothing_changed(monkeypatch):
    import utils.hooks
    monkeypatch.setattr(utils.hooks, "get_hook", lambda name: lambda org, user: (False, "limit reached"))
    with pytest.raises(rca_change.Refused):
        rca_change.describe("user", "org", "One cause.", "Another cause.")
