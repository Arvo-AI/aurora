"""A system's study: its sections, what each monitor is handed, and what its writer may send."""
import json
from types import SimpleNamespace

import pytest

from services.actions import monitor_checks, monitor_parts as mp, monitor_study

STUDY = """Notes before any section.
## System
A shop on aws 111. It needs Stripe.

## Front door
POST /pay answers.

## Part: Orders database
Postgres orders-db.
### Checks
count rows
```
## Part: not a heading
```
## Part: **payment** worker
Reads the queue.
## Checks
depth of the queue
"""


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    monkeypatch.delenv("AUTO_MONITORS_ENABLED", raising=False)
    monkeypatch.delenv("MONITOR_CHECKS_ENABLED", raising=False)


def test_a_study_is_read_by_its_headings():
    found = mp.split_study(STUDY)
    # Another heading after the last part is about the whole system.
    assert found["system"] == "Notes before any section.\nA shop on aws 111. It needs Stripe.\n\n## Checks\ndepth of the queue"
    assert found["front"] == "POST /pay answers."
    assert list(found["parts"]) == ["Orders database", "payment worker"]
    # A heading in a code block is no heading.
    assert "## Part: not a heading" in found["parts"]["Orders database"]
    assert found["parts"]["payment worker"] == "Reads the queue."


def test_what_stands_around_the_sections_belongs_to_the_system():
    study = ("# Study of shop\nOnly eu-west-1.\n## System\nA shop.\n## Needs\nStripe.\n## Front door\nPeople pay.\n"
             "## Part: db\nPostgres.\n## Ways it fails\nDisk.\n## Part: cache\nRedis.\n## Blind spots\nNo access to 222.\n"
             "## Summary\nNormal.")
    found = mp.split_study(study)
    assert found["system"] == ("# Study of shop\nOnly eu-west-1.\nA shop.\n## Needs\nStripe.\n"
                               "## Blind spots\nNo access to 222.\n## Summary\nNormal.")
    # Another heading between two parts is the first one's.
    assert found["parts"] == {"db": "Postgres.\n## Ways it fails\nDisk.", "cache": "Redis."}
    later = mp.system_study(study, ["db", "cache"])
    assert "Only eu-west-1." in later
    assert "No access to 222." in later


def test_a_heading_the_parts_use_inside_themselves_stays_in_the_last_one_too():
    study = ("## System\nA shop.\n## Part: db\nPostgres.\n## Checks\ncount rows\n## Part: cache\nRedis.\n## **checks**\nping\n"
             "## Blind spots\nNo access to 222.")
    found = mp.split_study(study)
    assert found["parts"] == {"db": "Postgres.\n## Checks\ncount rows", "cache": "Redis.\n## **checks**\nping"}
    assert found["system"] == "A shop.\n## Blind spots\nNo access to 222."


def test_two_sections_of_one_name_are_one_and_an_empty_one_is_none():
    found = mp.split_study("## Part: Cache\na\n## part:  cache\nb\n## Part: empty\n\n## Part:\nno name")
    assert found["parts"] == {"Cache": "a\nb", "empty": "## Part:\nno name"}


def test_a_code_block_that_is_never_closed_does_not_hide_the_parts_after_it():
    assert list(mp.split_study("## Part: a\n```\nx\n## Part: b\ny")["parts"]) == ["a", "b"]


@pytest.mark.parametrize("study", ["", "No headings at all.", "#### Part: x\ny", "    ## Part: x\ny"])
def test_a_study_without_the_headings_has_no_parts(study):
    assert mp.split_study(study) == {"system": "", "front": "", "parts": {}}


def test_a_part_is_handed_its_own_section_and_the_system_as_context():
    handed = mp.part_study(STUDY, "orders  DATABASE")
    assert handed.startswith("## Part: orders  DATABASE\nPostgres orders-db.")
    assert handed.endswith("## The system it belongs to (context, not your checks)\n" + mp.split_study(STUDY)["system"])
    assert "payment" not in handed
    # With either missing it is handed everything rather than half.
    assert mp.part_study(STUDY, "cache") == STUDY
    assert mp.part_study("## Part: a\nx", "a") == "## Part: a\nx"


def test_the_system_keeps_its_front_door_and_the_parts_nobody_else_watches():
    handed = mp.system_study(STUDY, ["orders database"])
    assert "POST /pay answers." in handed
    assert "Postgres orders-db." not in handed
    assert "## Part: payment worker\nReads the queue." in handed
    assert handed.endswith("do not repeat them. Look at one only when what you see points to it.\n- orders database")
    assert mp.system_study(STUDY, []) == STUDY
    assert mp.system_study("no headings", ["a"]) == "no headings"


def test_a_run_of_a_monitor_that_is_no_system_is_handed_what_it_always_was(monkeypatch):
    action = {"id": "a1"}
    monkeypatch.setattr(mp, "system_of", lambda user, action_id: None)
    assert mp.for_run("u1", action, STUDY) == (None, STUDY)
    assert mp.for_run("u1", action, None) == (None, None)
    # And so it is when that cannot be read: the run is not lost for it.
    monkeypatch.setattr(mp, "system_of", lambda user, action_id: 1 / 0)
    assert mp.for_run("u1", action, STUDY) == (None, STUDY)


def test_a_system_is_studied_part_by_part_only_where_parts_can_be_made(monkeypatch):
    system = {"account": "aws 111", "why": "Takes payments.", "parts": ["Orders database"]}
    monkeypatch.setattr(mp, "system_of", lambda user, action_id: system)
    assert mp.for_run("u1", {"id": "a1"}, None) == (system, None)
    assert mp.for_run("u1", {"id": "a1"}, STUDY) == (None, mp.system_study(STUDY, ["Orders database"]))
    monkeypatch.setenv("MONITOR_CHECKS_ENABLED", "false")
    assert mp.for_run("u1", {"id": "a1"}, None) == (None, None)


def test_the_study_of_a_system_asks_for_the_sections_that_are_then_read():
    action = {"id": "a1", "instructions": "People can pay."}
    text = "\n".join(monitor_study.first_run_lines(action, {"account": "aws 111", "why": "Takes payments."}))
    assert monitor_study.study_title(action) in text
    assert "Where it runs: aws 111" in text
    assert "Why Aurora chose it: Takes payments." in text
    assert "included, is level 3 (###), never ##:" in text
    found = mp.split_study(text)
    assert found["system"]
    assert found["front"]
    assert len(found["parts"]) == 1


# --- the tool ------------------------------------------------------------------------------------

@pytest.fixture
def tool(monkeypatch):
    from chat.backend.agent.tools import monitor_checks_tool
    import utils.cloud.cloud_utils as cloud_utils

    t = SimpleNamespace(saved=[], own=[], audited=[], done={"status": mp.SAVED, "alert_id": "p1", "made": "shop: cache", "left": ["queue"]},
                        meta={"action_id": "a1", "study_mark": "abcd1234", "system": True})
    monkeypatch.setattr(cloud_utils, "get_state_context", lambda: SimpleNamespace(
        trigger_source="monitor_checks", trigger_metadata=t.meta, session_id="s1"))
    monkeypatch.setattr(monitor_checks_tool, "_run_all", lambda user, action, checks: (checks, [], []))
    monkeypatch.setattr(monitor_checks_tool, "_audit_part", lambda *a: t.audited.append(a))
    monkeypatch.setattr(mp, "save_part", lambda *a: t.saved.append(a) or t.done)
    monkeypatch.setattr(monitor_checks, "save", lambda *a: t.own.append(a) or True)
    check = {"name": "c", "provider": "aws", "command": "sts get-caller-identity --query Account", "expect": "text",
             "op": "not_empty"}
    t.call = lambda **k: json.loads(monitor_checks_tool.save_monitor_checks([check], user_id="u1", **k))
    return t


def test_a_part_is_saved_as_its_own_and_the_answer_says_what_is_left(tool):
    assert tool.call(part=" cache ", watch="The cache answers.") == {"saved": 1, "part": "cache", "still_to_save": ["queue"]}
    (args,) = tool.saved
    assert args[:6] == ("u1", "s1", "a1", "abcd1234", "cache", "The cache answers.")
    assert tool.audited == [("u1", "p1", "The cache answers.")]
    tool.done = {"status": mp.SAVED, "alert_id": "p1", "left": []}
    assert "without part" in tool.call(part="cache", watch="w")["still_to_save"]
    assert len(tool.audited) == 1  # corrected, not made again
    assert tool.own == []


def test_without_a_part_it_is_the_systems_own_list(tool):
    assert tool.call() == {"saved": 1}
    assert tool.own
    assert tool.saved == []


def test_a_part_needs_a_sentence(tool):
    assert "send watch" in tool.call(part="cache")["error"]
    assert tool.saved == []


def test_the_writer_of_any_other_monitor_cannot_make_parts(tool):
    del tool.meta["system"]
    assert tool.call(part="cache", watch="w") == {"saved": 1}
    assert tool.saved == []
    assert len(tool.own) == 1


@pytest.mark.parametrize("done, key, said", [
    ({"status": mp.EXISTS}, "not_saved", "stays as it is"), ({"status": mp.DELETED}, "not_saved", "person deleted"),
    ({"status": mp.FULL, "room": 0, "why": "checks"}, "not_saved", "no room"),
    ({"status": mp.FULL, "room": 2, "why": "checks"}, "not_saved", "Send the 2"),
    ({"status": mp.FULL, "room": 0, "why": "parts"}, "not_saved", "has 10 parts"),
    ({"status": mp.UNKNOWN}, "error", "no part of that name"), ({"status": mp.STALE}, "error", "sentence was changed"),
])
def test_a_part_that_was_not_saved_is_explained(tool, done, key, said):
    tool.done = dict(done, left=[])
    answer = tool.call(part="cache", watch="w")
    assert said in answer[key]
    assert "saved" not in answer
    assert tool.audited == []
