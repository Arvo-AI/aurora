"""A question by text runs in the background, but a person asked it. It gets the
interactive prompt with the rules for a phone, not an alert investigation's: that
one opens with "investigating a production alert" and asks for 15 to 20 tool calls
and a list of validated fixes, whatever was asked."""

from types import SimpleNamespace

import pytest

from chat.backend.agent.prompt import composer


@pytest.fixture
def prompt_for(monkeypatch):
    from chat.backend.agent.skills.registry import SkillRegistry

    registry = SimpleNamespace(
        build_index=lambda user_id: "INTEGRATION INDEX",
        load_skills_for_rca=lambda **kwargs: "EVERY INVESTIGATION GUIDE",
    )
    monkeypatch.setattr(SkillRegistry, "get_instance", classmethod(lambda cls: registry))
    monkeypatch.setattr(composer, "build_memory_index", lambda user_id: "")
    monkeypatch.setattr(composer, "build_manual_vm_access_segment", lambda user_id: "")
    monkeypatch.setattr(composer, "build_provider_context_segment", lambda **kwargs: "")
    monkeypatch.setattr(composer, "build_prerequisite_segment", lambda **kwargs: "")

    def build(source, rca_context=None, is_background=True):
        state = SimpleNamespace(
            user_id="u1", is_background=is_background, trigger_source=source, rca_context=rca_context,
            model="anthropic/claude", incident_id=None, mode="ask",
        )
        return composer.assemble_system_prompt(composer.build_prompt_segments(["aws"], "ask", False, state))

    return build


def _alert(source):
    return {"source": source, "providers": ["aws"], "integrations": {}, "user_id": "u1"}


def test_a_text_is_not_treated_as_an_alert(prompt_for):
    prompt = prompt_for("text")
    assert "TEXT MESSAGE CONVERSATION" in prompt
    assert "MODE: ASK (READ-ONLY)" in prompt
    for investigation in ("investigating a production alert", "VALIDATED FIXES", "15-20+ tool calls",
                          "BACKGROUND RCA MODE", "EVERY INVESTIGATION GUIDE"):
        assert investigation not in prompt


def test_a_text_goes_without_the_rules_for_a_screen(prompt_for):
    """A minimum number of tool calls, and a report format for a page with panels."""
    prompt = prompt_for("text")
    assert "TOOL CALL MINIMUM" not in prompt
    assert "**Steps taken**" not in prompt


def test_a_text_knows_the_integrations_as_the_web_chat_does(prompt_for):
    assert "INTEGRATION INDEX" in prompt_for("text")
    assert "INTEGRATION INDEX" in prompt_for(None, is_background=False)


@pytest.mark.parametrize("source", ["slack", "grafana"])
def test_other_background_runs_keep_the_investigation_prompt(prompt_for, source):
    prompt = prompt_for(source, _alert(source))
    assert "investigating a production alert" in prompt
    assert "BACKGROUND RCA MODE" in prompt
    assert "TEXT MESSAGE CONVERSATION" not in prompt


def test_the_web_chat_prompt_is_unchanged(prompt_for):
    prompt = prompt_for(None, is_background=False)
    assert "TOOL CALL MINIMUM" in prompt and "**Steps taken**" in prompt
    assert "TEXT MESSAGE CONVERSATION" not in prompt


@pytest.mark.parametrize("name, line", [("Maya\n Ortiz", "The person texting is Maya Ortiz."), (None, None)])
def test_a_text_knows_who_is_texting(prompt_for, monkeypatch, name, line):
    monkeypatch.setattr("utils.auth.stateless_auth.get_user_display_name", lambda user_id: name)
    assert (line in prompt_for("text")) if line else ("The person texting" not in prompt_for("text"))
    assert "The person texting" not in prompt_for("slack", _alert("slack"))


@pytest.mark.parametrize("on", [True, False])
def test_a_text_is_told_how_to_answer_an_alert_only_where_people_get_them(prompt_for, monkeypatch, on):
    from utils.notifications import person_alerts

    monkeypatch.setattr(person_alerts, "is_on_for", lambda user_id: on and user_id == "u1")
    assert ("alert_most_likely_person" in prompt_for("text")) is on


def test_a_text_knows_what_time_it_is_where_they_are(prompt_for, monkeypatch):
    from utils.notifications import person_alerts
    monkeypatch.setattr(person_alerts, "local_time", lambda user_id: "Friday 2027-01-01 09:15 (EST)" if user_id == "u1" else "")
    assert "It is now Friday 2027-01-01 09:15 (EST) for them." in prompt_for("text")


def test_ask_mode_makes_an_alert_and_changes_nothing_else():
    from chat.backend.agent.prompt.provider_rules import build_ephemeral_rules

    rules = build_ephemeral_rules("ask")
    assert "NEVER create, modify, or delete resources" in rules and "manage_alert" in rules
    assert "manage_alert" not in build_ephemeral_rules("agent")


def test_a_text_is_given_the_start_of_an_incidents_link(prompt_for, monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example/")
    assert "https://aurora.example/incidents/ and its whole id" in prompt_for("text")
