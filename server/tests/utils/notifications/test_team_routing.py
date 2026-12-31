"""Platform-generic team routing: with Slack as the only connected platform the
prompt and dispatch are identical to the pre-refactor module (golden), one agent
run covers every connected platform, and the platform registries stay in step."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from services.channels import registry as channel_registry
from services.memory import PLATFORM_MEMORY_IDENTITIES, PlatformMemoryIdentity
from services.memory.platform_memory import PLATFORM_MEMORY_SPECS
from tests.utils.notifications import team_routing_golden as golden
from tests.utils.notifications.slack_fakes import folded_incident, standalone_incident
from utils.notifications import slack_team_routing as shim
from utils.notifications import team_routing as tr

SLACK = tr.SPECS["slack"]
OTHER = tr.PlatformRoutingSpec(
    platform="other", display_name="Other", surface_noun="Other channel",
    list_channels_tool="list_other", history_tool="other_history",
    post_tool="post_other", thread_param="reply_to", scope_examples="'x only'",
    mapping_example="\"<service> -> <chan>\"",
    connected_check=("builtins", "bool"),  # bool(user_id): connected for any user
)
# The memory ref comes from the identity registry, not the spec, so the prompt
# and the force-injector can never disagree about which entry to read.
OTHER_IDENTITY = PlatformMemoryIdentity("other", "context", "Other", frozenset({"other"}))


def _dispatch(fn, *, slack_connected=True, source_type="datadog", **incident):
    with patch("chat.backend.agent.tools.slack_tool.is_slack_connected", return_value=slack_connected), \
         patch("services.memory.incident_index.read_index", return_value=""), \
         patch("chat.background.task.create_background_chat_session", return_value="sess-1") as sess, \
         patch("chat.background.task.is_background_chat_allowed", return_value=True), \
         patch("chat.background.task.run_background_chat") as run_mock:
        result = fn("u1", standalone_incident(source_type=source_type, **incident))
    return result, run_mock, sess


def test_slack_prompt_matches_pre_refactor_golden():
    # Through the shim (what slack_notification_service calls) and the generic module.
    assert shim._build_prompt(standalone_incident(), "") == golden.STANDALONE_NO_INDEX
    assert shim._build_prompt(folded_incident(), golden.INDEX) == golden.FOLDED_WITH_INDEX
    assert tr._build_prompt(folded_incident(), golden.INDEX, [SLACK]) == golden.FOLDED_WITH_INDEX
    assert shim._recurrence_context(folded_incident()) == golden.RECURRENCE_FOLDED
    assert shim._recurrence_context(standalone_incident()) == ""
    # Platforms that share a thread parameter name it once.
    assert tr._recurrence_context(folded_incident(), [SLACK, SLACK]) == golden.RECURRENCE_FOLDED


def test_slack_only_dispatch_is_identical_to_pre_refactor():
    result, run_mock, sess = _dispatch(shim.trigger_team_routing_agent)
    assert result is True
    kwargs = run_mock.delay.call_args.kwargs
    assert kwargs["trigger_metadata"] == {
        "source": "team_routing",
        "incident_id": standalone_incident()["incident_id"],
    }
    assert kwargs["initial_message"] == golden.STANDALONE_NO_INDEX
    assert sess.call_args.kwargs["title"].startswith("Slack routing: High CPU")
    assert sess.call_args.kwargs["trigger_metadata"] == kwargs["trigger_metadata"]


def test_spec_fields_are_the_only_substitution_points():
    """A second platform must be able to swap every Slack-specific token."""
    with patch.dict(PLATFORM_MEMORY_IDENTITIES, {"other": OTHER_IDENTITY}):
        prompt = tr._build_prompt(folded_incident(), golden.INDEX, [OTHER])
    for slack_token in ("Slack", "get_connected_slack_channels", "get_channel_history",
                        "post_slack_message", "thread_ts", "#db-team", "#<channel>"):
        assert slack_token not in prompt, slack_token
    for token in ("Other channel", "context/Other", "list_other", "other_history",
                  "post_other(reply_to=...)", "'x only'", "\"<service> -> <chan>\"",
                  "using reply_to, rather than"):
        assert token in prompt, token
    # Untrusted blocks still fenced.
    assert "<<INCIDENT_TITLE>>\nHigh CPU\n<<END_INCIDENT_TITLE>>" in prompt
    assert "<<END_INCIDENT_INDEX>>" in prompt


def test_one_agent_run_covers_every_connected_platform():
    """Two connected platforms mean one session whose prompt describes the
    incident once and carries each platform's policy and tools, not two sessions."""
    with patch.dict(tr.SPECS, {"other": OTHER}), \
         patch.dict(PLATFORM_MEMORY_IDENTITIES, {"other": OTHER_IDENTITY}):
        result, run_mock, sess = _dispatch(tr.trigger_team_routing_agent)
        assert result is True
        run_mock.delay.assert_called_once()
        prompt = run_mock.delay.call_args.kwargs["initial_message"]
        assert prompt.count("<<INCIDENT_TITLE>>") == 1
        assert "any Slack team channel or Other channel about it" in prompt
        for token in ("context/Slack", "post_slack_message(thread_ts=...)",
                      "context/Other", "post_other(reply_to=...)"):
            assert token in prompt, token
        # Each section reads as if it were the only one ("post NOTHING and
        # stop"), so with several the prompt scopes them to their platform.
        assert tr._MULTI_PLATFORM_SCOPE in prompt
        assert sess.call_args.kwargs["title"].startswith("Slack + Other routing: High CPU")
        assert "platform" not in run_mock.delay.call_args.kwargs["trigger_metadata"]

        # A platform that is not connected is left out of the same single run.
        result, run_mock, sess = _dispatch(tr.trigger_team_routing_agent, slack_connected=False)
        assert result is True
        prompt = run_mock.delay.call_args.kwargs["initial_message"]
        assert "post_other(reply_to=...)" in prompt
        assert "post_slack_message" not in prompt
        assert tr._MULTI_PLATFORM_SCOPE not in prompt
        assert sess.call_args.kwargs["title"].startswith("Other routing: High CPU")


def test_a_failing_connection_check_only_drops_that_platform():
    """A platform whose connection check raises counts as not connected; the
    others still get their routing run."""
    broken = replace(OTHER, connected_check=("builtins", "int"))  # int("u1") raises
    with patch.dict(tr.SPECS, {"other": broken}), \
         patch.dict(PLATFORM_MEMORY_IDENTITIES, {"other": OTHER_IDENTITY}):
        result, run_mock, _sess = _dispatch(tr.trigger_team_routing_agent)
    assert result is True
    assert run_mock.delay.call_args.kwargs["initial_message"] == golden.STANDALONE_NO_INDEX


def test_provider_thread_sources_can_still_route_to_slack_and_teams():
    with patch.object(tr, "_is_connected", return_value=True):
        for source in ("cloudwatch", "sentry", "incidentio", "pagerduty", "gcpmonitoring", "vercel"):
            dispatched, run, _ = _dispatch(tr.trigger_team_routing_agent, source_type=source)
            assert dispatched
            kwargs = run.delay.call_args.kwargs
            assert "original provider alert thread separately in every Slack channel" in kwargs["initial_message"]
            assert "post_teams_message" in kwargs["initial_message"]
            assert "post_slack_message" in kwargs["initial_message"]


@pytest.mark.parametrize("alert_metadata, may_use_aws", [
    ({"access_as": "general_viewer"}, False), ({}, True), (None, True)])
def test_the_routing_run_keeps_the_limit_of_the_investigation(monkeypatch, alert_metadata, may_use_aws):
    """It posts about an investigation limited to what any viewer may use, so it is limited too."""
    from utils.auth import connector_access as ca

    monkeypatch.setattr(ca, "load_grants", lambda _uid: [ca.Grant("aws", "", "", "admin")])
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, _team: [])
    _, run_mock, sess = _dispatch(tr.trigger_team_routing_agent, alert_metadata=alert_metadata)

    meta = run_mock.delay.call_args.kwargs["trigger_metadata"]
    assert sess.call_args.kwargs["trigger_metadata"] == meta
    with ca.pin_run_access("u1", meta):
        assert ca.may_use("u1", "aws") is may_use_aws
        assert ca.may_use("u1", "slack") is True  # it can still post


def test_the_text_section_is_added_only_when_the_text_is_held():
    """With a text held for the run, the same prompt also chooses who gets it.
    Without one, the prompt is the pre-refactor one (the golden test above)."""
    prompt = tr._build_prompt(standalone_incident(), "", [SLACK], text_people=True)
    assert prompt.startswith(golden.STANDALONE_NO_INDEX.split("whether to tell")[0])
    assert "whether to tell any Slack team channel about it — and if so, how, and who gets the text about it." in prompt
    # The Slack section is untouched and the text section follows it.
    assert tr._policy_section(SLACK, "datadog") + "\n\n" + tr._TEXT_SECTION in prompt
    for token in ("list_text_recipients", "text_incident_report(people=[...ids...])",
                  "text_incident_report(people=[])", "send it to everyone on the list"):
        assert token in prompt, token
    assert "list_text_recipients" not in tr._build_prompt(standalone_incident(), "", [SLACK])


def test_the_laptop_section_is_added_only_when_the_finding_is_held():
    """With a finding held for the run, the same prompt also chooses whose laptop is told."""
    prompt = tr._build_prompt(standalone_incident(), "", [SLACK], laptop_people=True)
    assert prompt.startswith(golden.STANDALONE_NO_INDEX.split("whether to tell")[0])
    assert "whether to tell any Slack team channel about it — and if so, how, and whose laptop is told about it." in prompt
    assert tr._policy_section(SLACK, "datadog") + "\n\n" + tr._LAPTOP_SECTION in prompt
    for token in ("list_laptop_recipients", "send_laptop_finding(people=[...ids...])",
                  "send_laptop_finding(people=[])", "name everyone on the list"):
        assert token in prompt, token
    assert "list_laptop_recipients" not in tr._build_prompt(standalone_incident(), "", [SLACK])
    assert "list_laptop_recipients" not in tr._build_prompt(standalone_incident(), "", [SLACK], text_people=True)

    both = tr._build_prompt(standalone_incident(), "", [SLACK], text_people=True, laptop_people=True)
    assert "how, and who gets the text about it and whose laptop is told about it." in both
    assert both.endswith(tr._TEXT_SECTION + "\n\n" + tr._LAPTOP_SECTION)


def test_the_run_starts_for_the_laptops_alone():
    """No chat platform connected and no text: there is still the choice of whose laptop is told."""
    result, run_mock, sess = _dispatch(
        lambda user_id, incident: tr.trigger_team_routing_agent(user_id, incident, laptop_people=True),
        slack_connected=False,
    )
    assert result is True
    prompt = run_mock.delay.call_args.kwargs["initial_message"]
    assert "Decide, like an on-call teammate, whose laptop is told about it.\n\n" in prompt
    assert prompt.endswith(tr._LAPTOP_SECTION)
    assert "post_slack_message" not in prompt
    assert sess.call_args.kwargs["title"].startswith("Laptop routing: High CPU")


def test_the_run_starts_for_the_text_alone():
    """No chat platform connected: there is still the choice of who is texted."""
    result, run_mock, sess = _dispatch(
        lambda user_id, incident: tr.trigger_team_routing_agent(user_id, incident, text_people=True),
        slack_connected=False,
    )
    assert result is True
    prompt = run_mock.delay.call_args.kwargs["initial_message"]
    assert "Decide, like an on-call teammate, who gets the text about it.\n\n" in prompt
    assert prompt.endswith(tr._TEXT_SECTION)
    assert "post_slack_message" not in prompt
    assert sess.call_args.kwargs["title"].startswith("Text routing: High CPU")
    assert run_mock.delay.call_args.kwargs["mode"] == "agent"

    # With Slack connected the title names both, and without a held text nothing changes.
    _result, _run, sess = _dispatch(
        lambda user_id, incident: tr.trigger_team_routing_agent(user_id, incident, text_people=True))
    assert sess.call_args.kwargs["title"].startswith("Slack + Text routing: High CPU")
    result, run_mock, _sess = _dispatch(tr.trigger_team_routing_agent, slack_connected=False)
    assert result is False
    run_mock.delay.assert_not_called()


def test_platform_registries_stay_in_step():
    """A chat platform must be registered everywhere or nowhere: a routing spec
    without a memory identity raises when its prompt is built, and one without a
    memory spec or channel provider cannot be seeded or have channels."""
    platforms = set(tr.SPECS)
    assert platforms == set(PLATFORM_MEMORY_IDENTITIES)
    assert platforms == set(PLATFORM_MEMORY_SPECS)
    assert platforms == set(channel_registry.PROVIDERS)


def test_only_the_run_that_picks_whom_to_tell_goes_ahead_of_investigations():
    _result, run_mock, _sess = _dispatch(lambda user, incident: tr.trigger_team_routing_agent(user, incident, opening="- id ada"))
    assert run_mock.apply_async.call_args.kwargs["queue"] == "high" and not run_mock.delay.called
    assert run_mock.apply_async.call_args.kwargs["kwargs"]["trigger_metadata"]["opening"] is True
    _result, run_mock, _sess = _dispatch(tr.trigger_team_routing_agent)
    assert run_mock.delay.called and not run_mock.apply_async.called
