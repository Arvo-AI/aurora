"""Pure tests for the monitor VERDICT parser."""
import pytest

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


@pytest.mark.parametrize("line, expected", [
    ("**VERDICT:** OK", ("ok", None)),
    ("**VERDICT:** PROBLEM - disk is full", ("problem", "disk is full")),
    ("**VERDICT**: UNSURE could not reach the cluster", ("unsure", "could not reach the cluster")),
    ("`VERDICT: OK`", ("ok", None)),
    ("`VERDICT: PROBLEM queue is backing up`", ("problem", "queue is backing up")),
    ("### VERDICT: PROBLEM", ("problem", None)),
    ("- VERDICT: OK all good", ("ok", "all good")),
    ("> VERDICT: UNSURE", ("unsure", None)),
    ("  * **`VERDICT: OK`** fine", ("ok", "fine")),
])
def test_a_verdict_line_dressed_in_markdown_still_counts(line, expected):
    assert parse_verdict("Checked.\n" + line) == expected


def test_markdown_does_not_make_a_verdict_of_another_word():
    assert parse_verdict("**VERDICT:** OKAY then") == (None, None)
    assert parse_verdict("`NO VERDICT: OK`") == (None, None)
    assert parse_verdict("### The VERDICT: OK is in the middle of a line") == (None, None)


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


def test_the_step_that_writes_the_checks_is_not_the_runs_answer():
    from services.actions.monitor_checks import writer_prompt
    messages = [
        {"sender": "user", "text": "Tell me if orders stop"},
        {"sender": "bot", "text": "Orders flow.\nVERDICT: OK orders were placed."},
        {"sender": "user", "text": writer_prompt("Tell me if orders stop", "STUDY")},
        {"sender": "bot", "text": "Saved 12 checks.\nVERDICT: PROBLEM not a verdict"},
    ]
    assert verdict_from_messages(messages) == ("ok", "orders were placed.")
    # A person's own message that only quotes the line is an ordinary message.
    messages[2] = {"sender": "bot", "text": messages[2]["text"]}
    assert verdict_from_messages(messages)[0] == "problem"


def test_malformed_messages():
    assert verdict_from_messages(None) == (None, None)
    assert verdict_from_messages("not a list") == (None, None)
    assert verdict_from_messages([None, 3, {"sender": "bot"}]) == (None, None)


def test_prompt_is_at_most_four_lines():
    lines = monitor_prompt_lines()
    assert len(lines) <= 4
    assert any("VERDICT: OK" in line for line in lines)
