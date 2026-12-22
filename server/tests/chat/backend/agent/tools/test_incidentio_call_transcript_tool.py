"""get_incidentio_call_transcript reads an incident's Scribe calls within a budget."""
import json
from unittest.mock import patch

import chat.backend.agent.tools.incidentio_tool as tool

INCIDENT = "01G0J1EXE7AXZ2C93K61WBPYEH"
# The API lists sessions newest first.
SESSIONS = {
    "call_sessions": [
        {"id": "CALL2", "incident_id": INCIDENT, "started_at": "2026-12-01T11:00:00Z"},
        {"id": "CALL1", "incident_id": INCIDENT, "started_at": "2026-12-01T10:00:00Z",
         "ended_at": "2026-12-01T10:30:00Z"},
    ],
    "pagination_meta": {"page_size": 250},
}


def _entry(entry_id, content, name="Alice", medium="spoken"):
    return {"id": entry_id, "participant_name": name, "timestamp": "2026-12-01T10:01:00Z",
            "content": content, "medium": medium}


def _page(entries, after=None):
    meta = {"page_size": 250}
    if after:
        meta["after"] = after
    return {"call_transcript_entries": entries, "pagination_meta": meta}


def _run(responses, **kwargs):
    """Call the tool with a scripted API; return (payload, [(path, params)])."""
    seen = []

    def fake(api_key, method, path, params=None):
        assert method == "GET"
        seen.append((path, params))
        return responses[len(seen) - 1]

    with patch.object(tool, "_get_incidentio_credentials", return_value="key"), \
            patch.object(tool, "_api_request", side_effect=fake):
        payload = json.loads(tool.get_incidentio_call_transcript(
            kwargs.pop("incident_id", INCIDENT), user_id="u1", **kwargs))
    return payload, seen


def test_requires_a_user_and_a_connection():
    assert json.loads(tool.get_incidentio_call_transcript(INCIDENT))["error"] == "No user context available"
    with patch.object(tool, "_get_incidentio_credentials", return_value=None):
        missing = json.loads(tool.get_incidentio_call_transcript(INCIDENT, user_id="u1"))
    assert missing["error"] == "incident.io not connected"


def test_rejects_bad_ids_before_calling_the_api():
    for kwargs in (
        {"incident_id": " "},
        {"incident_id": "a" * 101},
        {"incident_id": "a b"},
        {"call_session_id": "x\ny"},
        {"after": "E1"},  # a cursor means nothing without the call it came from
    ):
        payload, seen = _run([], **kwargs)
        assert "Invalid" in payload["error"]
        assert seen == []


def test_reads_every_call_oldest_first_and_marks_chat_and_live_calls():
    payload, seen = _run([
        SESSIONS,
        _page([_entry("E1", "Checkout is 500ing"), _entry("E2", "rolling back", name="Bob", medium="call_chat")]),
        _page([_entry("E3", "Back up")]),
    ])
    assert seen[0] == ("/call_sessions", {"incident_id": INCIDENT, "page_size": 250})
    assert [p["call_session_id"] for _, p in seen[1:]] == ["CALL1", "CALL2"]
    first, second = payload["calls"]
    assert first["call_session_id"] == "CALL1"
    assert first["ended_at"] == "2026-12-01T10:30:00Z"
    assert first["transcript"] == [
        "[2026-12-01T10:01:00Z] Alice: Checkout is 500ing",
        "[2026-12-01T10:01:00Z] Bob (in-call chat): rolling back",
    ]
    assert second["ended_at"] is None
    assert second["transcript"] == ["[2026-12-01T10:01:00Z] Alice: Back up"]
    assert payload["total_calls"] == 2
    assert payload["note"] == tool._LIVE_NOTE
    assert not {"next", "error"} & payload.keys()


def test_lists_every_call_and_reads_the_oldest_first():
    newer = {"call_sessions": [SESSIONS["call_sessions"][0]], "pagination_meta": {"page_size": 250, "after": "C"}}
    older = {"call_sessions": [SESSIONS["call_sessions"][1]], "pagination_meta": {"page_size": 250}}
    payload, seen = _run([newer, older, _page([_entry("E1", "first")]), _page([])])
    assert seen[1] == ("/call_sessions", {"incident_id": INCIDENT, "page_size": 250, "after": "C"})
    assert payload["total_calls"] == 2
    assert [c["call_session_id"] for c in payload["calls"]] == ["CALL1", "CALL2"]


def test_an_incident_with_too_many_calls_says_so():
    endless = {"call_sessions": [SESSIONS["call_sessions"][0]], "pagination_meta": {"page_size": 250, "after": "C"}}
    payload, seen = _run([endless] * 4)
    assert len(seen) == 4
    assert "more than 1000 calls" in payload["error"]


def test_pages_until_the_api_stops_returning_after():
    # A short page with `after` set is not the end: incident.io says to page until it is gone.
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    payload, seen = _run([
        one_call,
        _page([_entry("E1", "first")], after="E1"),
        _page([_entry("E2", "second")]),
    ])
    assert seen[2][1]["after"] == "E1"
    assert len(payload["calls"][0]["transcript"]) == 2


def test_a_long_call_stops_at_the_budget_and_says_where_to_read_on():
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    big = "x" * 3_000
    entries = [_entry(f"E{i}", big) for i in range(40)]
    with patch.object(tool, "_TRANSCRIPT_CHAR_BUDGET", 10_000):
        payload, _ = _run([one_call, _page(entries, after="E39")])
    assert len(payload["calls"][0]["transcript"]) == 3
    assert payload["next"] == {"call_session_id": "CALL1", "after": "E2"}
    assert "read on" in payload["note"]


def _raw(responses):
    """The tool's result exactly as the agent's output cap sees it."""
    replies = iter(responses)
    with patch.object(tool, "_get_incidentio_credentials", return_value="key"), \
            patch.object(tool, "_api_request", side_effect=lambda *a, **k: next(replies)):
        return tool.get_incidentio_call_transcript(INCIDENT, user_id="u1")


def test_a_full_result_passes_the_output_cap_untouched():
    # Text that grows when escaped, in many calls: the whole result still fits,
    # so the agent reads the words rather than a summary of them.
    from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS
    calls = [{"id": f"CALL{i}", "incident_id": INCIDENT, "started_at": "2026-12-01T10:00:00Z",
              "ended_at": "2026-12-01T10:30:00Z"} for i in range(60)]
    awkward = '"\\' * 1_300 + "\u6545\u969c\U0001F525"
    pages = [_page([_entry(f"E{c}-{i}", awkward, name='"' * 100) for i in range(3)]) for c in range(60)]
    raw = _raw([{"call_sessions": calls}, *pages])
    assert len(raw) <= PASS_THROUGH_CHARS
    assert "next" in json.loads(raw)


def test_a_single_worst_case_entry_always_fits_so_reading_moves_on():
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    worst = _entry("E1", "\x01" * 50_000, name="\x01" * 500)
    payload = json.loads(_raw([one_call, _page([worst], after="E1"), _page([])]))
    assert len(payload["calls"][0]["transcript"]) == 1


def test_timestamps_drop_microseconds_and_notes_come_before_the_calls():
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    entry = dict(_entry("E1", "hi"), timestamp="2026-12-01T10:01:00.801578Z")
    with patch.object(tool, "_TRANSCRIPT_MAX_REQUESTS", 1):
        payload, _ = _run([one_call, _page([entry], after="E1")])
    assert payload["calls"][0]["transcript"] == ["[2026-12-01T10:01:00Z] Alice: hi"]
    assert list(payload) == ["incident_id", "total_calls", "note", "next", "calls"]


def test_reading_on_starts_at_the_given_call_and_entry():
    payload, seen = _run(
        [SESSIONS, _page([_entry("E9", "later")]), _page([])],
        call_session_id="CALL1", after="E2",
    )
    assert seen[1][1] == {"call_session_id": "CALL1", "page_size": 250, "after": "E2"}
    # The next call starts from its beginning.
    assert "after" not in seen[2][1]
    assert payload["calls"][0]["transcript"] == ["[2026-12-01T10:01:00Z] Alice: later"]


def test_a_call_session_from_another_incident_is_refused():
    payload, seen = _run([SESSIONS], call_session_id="OTHER")
    assert payload["error"] == "That call_session_id is not one of this incident's calls"
    assert len(seen) == 1


def test_the_request_cap_bounds_one_tool_call():
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    pages = [_page([_entry(f"E{i}", "hi")], after=f"E{i}") for i in range(20)]
    payload, seen = _run([one_call, *pages])
    assert len(seen) == 1 + tool._TRANSCRIPT_MAX_REQUESTS
    assert payload["next"] == {"call_session_id": "CALL1", "after": f"E{tool._TRANSCRIPT_MAX_REQUESTS - 1}"}


def test_an_oversized_entry_is_cut():
    one_call = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    payload, _ = _run([one_call, _page([_entry("E1", "y" * 50_000, name="n" * 500)])])
    [line] = payload["calls"][0]["transcript"]
    assert line.endswith(tool._CUT_MARK)
    assert len(line) < tool._MAX_ENTRY_CHARS + tool._MAX_NAME_CHARS + len(tool._CUT_MARK) + 40


def test_no_calls_and_empty_transcripts_say_why():
    none, _ = _run([{"call_sessions": []}])
    assert none["calls"] == []
    assert none["note"] == tool._NO_CALLS_NOTE
    # Transcripts turned off in the org: the API answers an empty list, not an error.
    ended = {"call_sessions": [SESSIONS["call_sessions"][1]]}
    empty, _ = _run([ended, _page([])])
    assert empty["note"] == tool._EMPTY_CALLS_NOTE
    # A call that has just started has said nothing yet, which is not a failure.
    live = {"call_sessions": [SESSIONS["call_sessions"][0]]}
    starting, _ = _run([live, _page([])])
    assert starting["note"] == tool._LIVE_NOTE


def test_a_key_without_the_transcript_permission_is_told_which_one():
    payload, _ = _run([{"error": "API key lacks required permissions", "status_code": 403}])
    assert "View call sessions and the transcripts Scribe captured" in payload["error"]
    no_credit, _ = _run([SESSIONS, {"error": "x", "status_code": 402}])
    assert "credits" in no_credit["error"]


def test_a_failure_after_some_transcript_keeps_what_was_read():
    payload, _ = _run([SESSIONS, _page([_entry("E1", "said")]), {"error": "timed out"}])
    assert payload["calls"][0]["transcript"] == ["[2026-12-01T10:01:00Z] Alice: said"]
    assert payload["error"] == "timed out"
    assert payload["next"] == {"call_session_id": "CALL2", "after": None}


def test_incident_summaries_carry_the_number_people_use():
    # Asked about "INC-2131", the agent finds its id in the incident list by this.
    summary = tool._format_incident_summary({"id": INCIDENT, "reference": "INC-2131", "name": "Checkout down"})
    assert summary["reference"] == "INC-2131"
