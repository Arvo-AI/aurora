"""The "worth a look" tier: how many posts a channel gets, which failures get
them, and that a post can never turn into a notification.
"""

from datetime import datetime, timedelta, timezone

from services.detection.access import blind_message
from services.detection.attention import (
    BASE_WEEKLY_BUDGET,
    MAX_WEEKLY_BUDGET,
    strongest_first,
    weekly_budget,
    worth_a_look_message,
)
from services.detection.record import PatternRecord

_NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)


def _candidate(name, pattern, hours_ago, **overrides):
    candidate = {
        "fire_id": name, "check_id": name, "name": name, "asset": "checkout", "pattern": pattern,
        "prediction": "checkout has fewer than 2 Running pods", "observed": "1",
        "assertion": {"expect": "lines", "op": "gte", "value": 2},
        "origin": {"kind": "person", "ref": "Riley"},
        "fired_at": _NOW - timedelta(hours=hours_ago), "hours_failing": float(hours_ago),
    }
    candidate.update(overrides)
    return candidate


def test_posts_that_pointed_at_nothing_shrink_the_budget_to_zero_and_no_further():
    assert weekly_budget(0, 0) == BASE_WEEKLY_BUDGET
    assert weekly_budget(0, BASE_WEEKLY_BUDGET) == 0
    assert weekly_budget(0, 50) == 0


def test_posts_that_pointed_at_real_incidents_grow_the_budget_up_to_the_cap():
    assert weekly_budget(2, 0) == BASE_WEEKLY_BUDGET + 2
    assert weekly_budget(50, 0) == MAX_WEEKLY_BUDGET


def test_a_kind_of_check_that_has_been_right_goes_before_an_older_unproven_failure():
    unproven_old = _candidate("unproven", "new-kind", hours_ago=30)
    trusted_recent = _candidate("trusted", "known-kind", hours_ago=3)
    records = {"known-kind": PatternRecord(hits=2, false_fires=0)}

    ordered = strongest_first([unproven_old, trusted_recent], records)

    assert [c["name"] for c in ordered] == ["trusted", "unproven"]


def test_among_equals_the_longest_failure_goes_first():
    ordered = strongest_first(
        [_candidate("recent", "k", hours_ago=3), _candidate("old", "k", hours_ago=30)], {},
    )
    assert [c["name"] for c in ordered] == ["old", "recent"]


def test_text_from_a_model_or_a_customer_system_cannot_mention_anyone():
    # The tier's promise is "no mention". A check name, a prediction or command
    # output carrying Slack mention syntax must arrive as plain characters.
    hostile = _candidate(
        "<!channel> urgent", "k", hours_ago=3,
        asset="<@U123ABC>", prediction="<!here> look", observed="<!everyone> & more",
    )
    message = worth_a_look_message(hostile, budget=3)
    assert "<!" not in message
    assert "<@" not in message

    blind = blind_message("gcp <!channel>", 2, "denied for <@U123ABC>")
    assert "<!" not in blind
    assert "<@" not in blind


def test_the_post_says_how_long_it_has_failed_and_why_aurora_watches():
    message = worth_a_look_message(_candidate("checkout running pods", "k", hours_ago=2.5), budget=3)
    assert "2h 30m" in message
    assert "Riley asked Aurora to watch this" in message
    assert "at least 2" in message


class _Slack:
    def __init__(self, outcome):
        self.outcome = outcome

    def send_message(self, channel, text, thread_ts=None, blocks=None):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_only_a_post_slack_refused_may_be_tried_again():
    # A request that died in transit may already have been posted. Trying again
    # could post it twice, in the one tier that promises to be quiet.
    from connectors.slack_connector.client import SlackAPIError
    from services.detection import runner

    assert runner._send(_Slack({"ok": True, "ts": "1.2"}), "C1", "x") == ("1.2", False)
    assert runner._send(_Slack(SlackAPIError("channel_not_found")), "C1", "x") == (None, True)
    assert runner._send(_Slack(ConnectionError("reset by peer")), "C1", "x") == (None, False)


class _SlackUser:
    def __init__(self, tz_offset):
        self.tz_offset = tz_offset

    def _make_request(self, method, endpoint, params):
        if isinstance(self.tz_offset, Exception):
            raise self.tz_offset
        return {"ok": True, "user": {"tz_offset": self.tz_offset}}


def test_a_post_waits_for_a_weekday_daytime_where_the_team_is():
    from datetime import datetime, timezone

    from services.detection.attention import working_hours_now

    tuesday_0700_utc = datetime(2026, 11, 24, 7, 0, tzinfo=timezone.utc)
    assert not working_hours_now(_SlackUser(0), "U1", now=tuesday_0700_utc)          # 07:00 in London
    assert working_hours_now(_SlackUser(3600), "U1", now=tuesday_0700_utc)           # 08:00 in Paris
    assert not working_hours_now(_SlackUser(-5 * 3600), "U1", now=tuesday_0700_utc)  # 02:00 in Toronto
    saturday_noon_utc = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    assert not working_hours_now(_SlackUser(0), "U1", now=saturday_noon_utc)


def test_an_unknown_timezone_falls_back_to_utc_and_still_keeps_the_weekend_clear():
    from datetime import datetime, timezone

    from services.detection.attention import working_hours_now

    tuesday_noon_utc = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    saturday_noon_utc = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    unknown = ((_SlackUser(ConnectionError("slack down")), "U1"), (_SlackUser(None), "U1"), (_SlackUser(0), None))
    for client, installer in unknown:
        # It still goes out, so an install with no timezone is not silent for good...
        assert working_hours_now(client, installer, now=tuesday_noon_utc)
        # ...and not on a Saturday.
        assert not working_hours_now(client, installer, now=saturday_noon_utc)


def test_a_post_full_of_escaped_characters_still_fits_in_one_slack_section():
    from services.detection.attention import worth_a_look_blocks

    candidate = {"fire_id": "f1", "name": "n", "asset": "checkout", "hours_failing": 2,
                 "prediction": "&" * 400, "assertion": {"expect": "number", "op": "lt", "value": 5},
                 "observed": "&" * 500, "origin": {"kind": "gap", "ref": ""}}
    text = worth_a_look_blocks(candidate, 3)[0]["text"]["text"]
    assert len(text) <= 3000
    assert not text.rstrip("…").endswith(("&", "&a", "&am", "&amp"))   # no half-escaped character


# ---------------------------------------------------------------------------
# The same notice by text: its own channel, with or without Slack.
# ---------------------------------------------------------------------------


class _Ledger:
    """attention's claim, record and release as plain records of what was called."""

    def __init__(self, monkeypatch, texted):
        from services.detection import attention
        from utils.notifications import dispatcher

        self.claims, self.recorded, self.released, self.texts, self.rules = [], [], [], [], []
        monkeypatch.setattr(attention, "channel_budget", lambda cur, org_id, channel: (3, 0))
        monkeypatch.setattr(attention, "claim", lambda cur, org_id, fire_id, channel: self.claims.append((fire_id, channel)) or True)
        monkeypatch.setattr(attention, "record_post", lambda cur, fire_id, ts: self.recorded.append((fire_id, ts)))
        monkeypatch.setattr(attention, "release", lambda cur, fire_id: self.released.append(fire_id))
        monkeypatch.setattr(
            dispatcher, "notify_worth_a_look",
            lambda org_id, candidate, awake=None: (
                self.texts.append((org_id, candidate["fire_id"])), self.rules.append(awake), texted,
            )[-1],
        )


class _Conn:
    def commit(self):
        pass


def test_without_slack_the_notice_goes_by_text_and_is_counted_under_its_own_budget(monkeypatch):
    from services.detection import attention, runner

    ledger = _Ledger(monkeypatch, texted=2)
    runner._post_worth_a_look(None, _Conn(), None, "org-1", attention.TEXT_CHANNEL, [_candidate("f1", "k", 3)])
    assert ledger.claims == [("f1", "text")]
    assert ledger.texts == [("org-1", "f1")]
    # Kept: people were told. There is no Slack post to reply under when it clears.
    assert ledger.recorded == [("f1", attention.TS_UNKNOWN)]
    assert ledger.released == []


def test_without_slack_a_notice_that_reached_no_phone_is_given_back(monkeypatch):
    from services.detection import attention, runner

    ledger = _Ledger(monkeypatch, texted=0)
    runner._post_worth_a_look(None, _Conn(), None, "org-1", attention.TEXT_CHANNEL, [_candidate("f1", "k", 3)])
    assert ledger.released == ["f1"]
    assert ledger.recorded == []


def test_with_slack_the_text_goes_out_as_well_as_the_post(monkeypatch):
    from services.detection import runner

    ledger = _Ledger(monkeypatch, texted=1)
    runner._post_worth_a_look(None, _Conn(), _Slack({"ok": True, "ts": "1.2"}), "org-1", "C1", [_candidate("f1", "k", 3)])
    assert ledger.claims == [("f1", "C1")]
    assert ledger.texts == [("org-1", "f1")]
    assert ledger.recorded == [("f1", "1.2")]


def test_a_post_slack_refuses_does_not_stop_the_text(monkeypatch):
    from connectors.slack_connector.client import SlackAPIError
    from services.detection import attention, runner

    ledger = _Ledger(monkeypatch, texted=1)
    refused = _Slack(SlackAPIError("channel_not_found"))
    runner._post_worth_a_look(None, _Conn(), refused, "org-1", "C1", [_candidate("f1", "k", 3)])
    assert ledger.texts == [("org-1", "f1")]
    assert ledger.recorded == [("f1", attention.TS_UNKNOWN)]
    assert ledger.released == []


def test_a_post_slack_refuses_with_nobody_to_text_is_still_tried_again(monkeypatch):
    from connectors.slack_connector.client import SlackAPIError
    from services.detection import runner

    ledger = _Ledger(monkeypatch, texted=0)
    refused = _Slack(SlackAPIError("channel_not_found"))
    runner._post_worth_a_look(None, _Conn(), refused, "org-1", "C1", [_candidate("f1", "k", 3)])
    assert ledger.released == ["f1"]
    assert ledger.recorded == []


# ---------------------------------------------------------------------------
# Quiet hours of the text: weekday daytime on the clock of the person texted.
# ---------------------------------------------------------------------------


def test_daytime_is_told_on_the_persons_own_clock():
    from datetime import datetime, timezone

    from services.detection.attention import daytime_in

    tuesday_1700_utc = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)
    assert daytime_in("America/Los_Angeles", now=tuesday_1700_utc)       # 09:00 Tuesday
    assert daytime_in("America/Toronto", now=tuesday_1700_utc)           # 12:00 Tuesday
    assert not daytime_in("Asia/Tokyo", now=tuesday_1700_utc)            # 02:00 Wednesday
    assert not daytime_in("Europe/Paris", now=datetime(2026, 11, 24, 19, 0, tzinfo=timezone.utc))  # 20:00, over
    # Saturday in Tokyo while it is still Friday afternoon in Los Angeles.
    saturday_tokyo = datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc)
    assert not daytime_in("Asia/Tokyo", now=saturday_tokyo)              # 09:30 Saturday
    assert daytime_in("America/Los_Angeles", now=saturday_tokyo)         # 16:30 Friday


def test_daytime_is_unknown_without_a_timezone_this_server_knows():
    from services.detection.attention import daytime_in

    assert daytime_in(None) is None
    assert daytime_in("") is None
    assert daytime_in("Mars/Olympus_Mons") is None


def test_a_person_with_no_timezone_follows_the_clock_the_notice_went_by(monkeypatch):
    from services.detection import attention, runner

    monkeypatch.setattr(attention, "daytime_in", lambda name, now=None: {"awake/zone": True, "asleep/zone": False}.get(name))
    for organization_daytime in (True, False):
        awake = runner._awake(organization_daytime)
        assert awake("awake/zone") is True
        assert awake("asleep/zone") is False
        assert awake(None) is organization_daytime


def test_the_quiet_hours_rule_reaches_the_text(monkeypatch):
    from services.detection import attention, runner

    ledger = _Ledger(monkeypatch, texted=1)
    rule = runner._awake(True)
    runner._post_worth_a_look(None, _Conn(), None, "org-1", attention.TEXT_CHANNEL, [_candidate("f1", "k", 3)], rule)
    assert ledger.rules == [rule]
