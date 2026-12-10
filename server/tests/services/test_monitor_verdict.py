"""Pure tests for the monitor VERDICT parser."""
from services.actions.monitor_verdict import (
    MAX_SUMMARY_CHARS,
    final_assistant_text,
    monitor_prompt_lines,
    parse_verdict,
    verdict_from_messages,
)


def test_ok_line():
    assert parse_verdict("Checked.\nVERDICT: OK Disk is at 40 percent.") == ("ok", "Disk is at 40 percent.")


def test_problem_and_unsure():
    assert parse_verdict("VERDICT: PROBLEM Queue is backing up")[0] == "problem"
    assert parse_verdict("VERDICT: UNSURE Could not reach the cluster")[0] == "unsure"


def test_case_markdown_and_separator():
    assert parse_verdict("**VERDICT: ok** - all good") == ("ok", "all good")


def test_last_verdict_line_wins():
    assert parse_verdict("VERDICT: OK fine\nmore\nVERDICT: PROBLEM now broken") == ("problem", "now broken")


def test_missing_or_bad_verdict_is_none():
    assert parse_verdict("All looks fine.") == (None, None)
    assert parse_verdict("VERDICT: MAYBE who knows") == (None, None)
    assert parse_verdict("The VERDICT: OK is in the middle of a line") == (None, None)
    assert parse_verdict(None) == (None, None)
    assert parse_verdict("") == (None, None)


def test_empty_summary_is_none():
    assert parse_verdict("VERDICT: OK") == ("ok", None)


def test_summary_is_cut():
    verdict, summary = parse_verdict("VERDICT: OK " + "x" * 1000)
    assert verdict == "ok"
    assert len(summary) == MAX_SUMMARY_CHARS


def test_final_assistant_text_takes_last_bot_message_with_text():
    messages = [
        {"sender": "user", "text": "go"},
        {"sender": "bot", "text": "VERDICT: PROBLEM old"},
        {"sender": "bot", "text": "VERDICT: OK new"},
        {"sender": "bot", "text": ""},
    ]
    assert final_assistant_text(messages) == "VERDICT: OK new"
    assert verdict_from_messages(messages) == ("ok", "new")


def test_malformed_messages():
    assert verdict_from_messages(None) == (None, None)
    assert verdict_from_messages("not a list") == (None, None)
    assert verdict_from_messages([None, 3, {"sender": "bot"}]) == (None, None)


def test_prompt_is_at_most_four_lines():
    lines = monitor_prompt_lines()
    assert len(lines) <= 4
    assert any("VERDICT: OK" in line for line in lines)
