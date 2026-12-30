"""Regular-chat tool calls are recorded in execution_steps.

Before, only incident (RCA) sessions persisted steps, so a failed tool call in
an ordinary chat could only be found by opening that chat.
"""

import logging
from unittest.mock import MagicMock

import pytest

import chat.backend.agent.utils.tool_context_capture as mod

ToolContextCapture = mod.ToolContextCapture


@pytest.fixture
def db(monkeypatch):
    cur = MagicMock()
    cur.fetchone.return_value = (42,)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(mod, "db_pool", pool)
    monkeypatch.setattr(mod, "set_rls_context", lambda *a, **k: "org-1")
    return cur


def test_chat_session_persists_and_counts_steps_per_session(db):
    cap = ToolContextCapture("sess-1", "user-1", incident_id=None, org_id="org-1")
    assert cap._persist_steps

    step = cap._record_step_start("cloud_exec", {"command": "s3 ls"}, "tc-1")
    assert step.result(timeout=5) == 42   # regular chats write off the event loop
    sql, params = db.execute.call_args.args
    assert "incident_id IS NULL AND session_id = %s" in sql
    assert params[0] is None            # incident_id
    assert params[2] == "org-1"         # org_id set explicitly (no parent incident)
    assert params[-1] == "sess-1"


def test_incident_session_still_counts_steps_per_incident(db):
    cap = ToolContextCapture("sess-1", "user-1", incident_id="inc-1", org_id="org-1")
    cap._record_step_start("cloud_exec", {}, "tc-1")
    sql, params = db.execute.call_args.args
    assert "WHERE incident_id = %s" in sql
    assert params[-1] == "inc-1"


def test_chat_org_is_resolved_when_not_given(monkeypatch):
    import utils.auth.stateless_auth as sa
    monkeypatch.setattr(sa, "get_org_id_for_user", lambda uid: "org-9")
    cap = ToolContextCapture("sess-1", "user-1")
    assert cap.org_id == "org-9" and cap._persist_steps


def test_no_org_disables_persistence(monkeypatch):
    import utils.auth.stateless_auth as sa
    monkeypatch.setattr(sa, "get_org_id_for_user", lambda uid: None)
    cap = ToolContextCapture("sess-1", "user-1")
    assert not cap._persist_steps
    assert cap._record_step_start("x", {}) is None


def test_org_moves_carry_chat_tool_calls():
    from utils.db import org_backfill

    for fn in (org_backfill.backfill_user_org_data, org_backfill.migrate_user_to_org):
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.rowcount = 3
        fn(cur, "user-1", "org-2")
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        moved = [s for s in sqls if "UPDATE execution_steps es" in s]
        assert moved, fn.__name__
        assert "es.incident_id IS NULL" in moved[0]
        assert "split_part(es.session_id, '::', 1)" in moved[0]


def test_incident_steps_stay_synchronous(db):
    cap = ToolContextCapture("sess-1", "user-1", incident_id="inc-1", org_id="org-1")
    assert cap._record_step_start("cloud_exec", {}, "tc-1") == 42


def test_chat_step_end_runs_after_its_start_with_call_time_timestamp(db, monkeypatch):
    import threading
    from concurrent.futures import Future

    gate = threading.Event()
    real_insert = ToolContextCapture._insert_step

    def slow_insert(self, *args):
        gate.wait(timeout=5)                       # hold the INSERT until end() is queued
        return real_insert(self, *args)

    monkeypatch.setattr(ToolContextCapture, "_insert_step", slow_insert)
    cap = ToolContextCapture("sess-1", "user-1", org_id="org-1")
    step = cap._record_step_start("cloud_exec", {}, "tc-1")
    assert isinstance(step, Future)
    cap._record_step_end(step, '{"error": "AccessDenied"}')
    gate.set()
    mod._STEP_WRITER.submit(lambda: None).result(timeout=5)   # drain the queue
    for _ in range(50):
        if any("UPDATE execution_steps" in c.args[0] for c in db.execute.call_args_list):
            break
        threading.Event().wait(0.02)
    statements = [c.args[0] for c in db.execute.call_args_list if c.args[0].lstrip().startswith(("INSERT", "UPDATE"))]
    assert "INSERT" in statements[0] and "UPDATE" in statements[-1]
    update_params = next(c.args[1] for c in db.execute.call_args_list if "UPDATE execution_steps" in c.args[0])
    assert update_params[0] == "error" and update_params[-1] == 42


def test_large_tool_inputs_are_capped_and_stay_valid_json():
    import json
    stored = mod._capped_input_json({"command": "x" * 50_000})
    assert len(stored) < mod.STEP_INPUT_MAX_CHARS + 100
    assert json.loads(stored)["_truncated"] is True
    assert json.loads(mod._capped_input_json({"command": "ls"})) == {"command": "ls"}


def test_step_index_allocation_is_serialized_per_chat(db):
    cap = ToolContextCapture("sess-1", "user-1", incident_id="inc-1", org_id="org-1")
    cap._record_step_start("cloud_exec", {}, "tc-1")
    sqls = [c.args[0] for c in db.execute.call_args_list]
    lock = next(i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql)
    insert = next(i for i, sql in enumerate(sqls) if "INSERT INTO execution_steps" in sql)
    assert lock < insert                                         # same transaction, before MAX+1
    assert db.execute.call_args_list[lock].args[1] == ("execution_steps:inc-1",)
    chat = ToolContextCapture("sess-9", "user-1", org_id="org-1")
    chat._record_step_start("cloud_exec", {}, "tc-2").result(timeout=5)
    assert ("execution_steps:sess-9",) in [c.args[1] for c in db.execute.call_args_list
                                           if "pg_advisory_xact_lock" in c.args[0]]


def test_a_personal_memory_call_is_recorded_without_its_note(db, caplog):
    """Auditors read these rows, so a person's note is in neither column, nor in the log."""
    cap = ToolContextCapture("sess-1", "user-1", incident_id="inc-1", org_id="org-1")
    with caplog.at_level(logging.DEBUG):
        call_id = cap.capture_tool_start(
            "write_memory", {"category": "personal", "title": "Style", "content": "Short answers."}, "tc-1"
        )
        cap.capture_tool_end(call_id, '{"status": "ok", "message": "Memory created: personal/Style."}')
        cap.get_collected_tool_messages()
    assert "Style" not in caplog.text
    assert "Short answers" not in caplog.text
    assert "write_memory" in caplog.text

    written = " ".join(str(call.args) for call in db.execute.call_args_list)
    assert "Short answers" not in written
    assert "Style" not in written
    assert '"category": "personal"' in written
    assert "withheld" in written


def test_a_long_personal_result_is_not_summarized_for_the_saved_context(db, monkeypatch):
    """A summary would carry no mark and be saved as ordinary tool output."""
    summarize = MagicMock()
    monkeypatch.setattr(mod, "count_tokens", lambda _text: 10 ** 6, raising=False)
    cap = ToolContextCapture("sess-1", "user-1", incident_id="inc-1", org_id="org-1")
    cap._store_summarized_result = summarize
    note = '{"memory": "personal", "content": "Short answers."}'

    call_id = cap.capture_tool_start("read_memory", {"category": "personal", "title": "Style"}, "tc-1")
    cap.capture_tool_end(call_id, note)

    summarize.assert_not_called()
    assert cap.collected_tool_messages[-1].content == note  # the model still reads it


def test_a_personal_call_stopped_before_it_ran_leaves_no_note_in_its_cancelled_result(db):
    """Stop is pressed while a personal write waits behind a slow tool. The
    result made up for it can be saved under the other tool's call id, so it
    must not carry the write's arguments."""
    from langchain_core.messages import ToolMessage

    from services.memory.saved_text import is_personal_result

    cap = ToolContextCapture("sess-1", "user-1", org_id="org-1")
    cap.capture_tool_start("write_memory", {"category": "personal", "title": "Style", "content": "SENTINEL-7f3a"}, "tc-1")
    cap.capture_tool_start("cloud_exec", {"command": "kubectl get pods"}, "tc-2")

    results = {m.name: m for m in cap.get_collected_tool_messages() if isinstance(m, ToolMessage)}

    assert set(results) == {"write_memory", "cloud_exec"}
    assert "SENTINEL-7f3a" not in results["write_memory"].content
    assert is_personal_result(results["write_memory"].content, "write_memory")
    assert "kubectl get pods" in results["cloud_exec"].content
