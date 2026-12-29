"""The source-specific "critical requirements" segment is a table lookup; Slack
and Google Chat must still get their own segment and everything else the general
one, or @mention replies lose their reply-format instructions."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from chat.backend.agent.prompt import background as bg


def _segments_for(source: str, **trigger_metadata) -> list:
    appended = []

    def fake_append(parts, name, *args, **kwargs):
        appended.append(name)

    state = SimpleNamespace(
        is_background=True,
        rca_context={"source": source, "providers": ["aws"], "integrations": {},
                     "trigger_metadata": trigger_metadata or None},
        model="anthropic/claude",
    )
    with patch.object(bg, "_append_segment", side_effect=fake_append):
        bg.build_background_mode_segment(state)
    return appended


@pytest.mark.parametrize("source,expected", [
    ("slack", "background_source_slack"),
    ("SLACK", "background_source_slack"),
    ("teams", "background_source_teams"),
    ("google_chat", "background_source_google_chat"),
])
def test_platform_sources_pick_their_segment(source, expected):
    names = _segments_for(source)
    assert expected in names
    assert "background_source_general" not in names


@pytest.mark.parametrize("source", ["grafana", "chat", "team_routing"])
def test_other_sources_fall_through_to_general(source):
    names = _segments_for(source)
    assert "background_source_general" in names
    assert "background_source_slack" not in names
    assert "background_source_teams" not in names


@pytest.mark.parametrize("source, metadata, told", [
    ("slack", {"follows_rca": True}, True),
    ("slack", {}, False),                      # a question in a chat of its own
    ("teams", {"follows_rca": True}, False),   # only Slack posts the rewritten report
    ("grafana", {"follows_rca": True}, False),
])
def test_only_a_slack_follow_up_on_an_investigation_is_told_its_report_is_rewritten(source, metadata, told):
    names = _segments_for(source, **metadata)
    assert ("background_slack_follow_up" in names) is told


def test_the_follow_up_segment_exists_and_follows_the_slack_one():
    from chat.backend.agent.skills.loader import BACKGROUND_RCA_DIR, load_core_prompt

    text = load_core_prompt(BACKGROUND_RCA_DIR, segments=["background_slack_follow_up"])
    assert "Both are done for you" in text
    names = _segments_for("slack", follows_rca=True)
    assert names.index("background_slack_follow_up") == names.index("background_source_slack") + 1
