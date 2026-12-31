"""Personal memory against Postgres: who a note belongs to, what removal and a
move between orgs do to it, and two writes at once.

Skipped when Postgres is not reachable. Each test gets a database of its own.
The table is created from the statement ``db_utils`` runs, so the foreign key
and the unique key are the real ones.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg2
import pytest

from services.memory import personal
from tests.conftest import _try_postgres_connection
from utils.db.org_backfill import _USER_SCOPED_TABLES_SQL, migrate_user_to_org

ORG, OTHER_ORG = "org-1", "org-2"
ALICE, BOB = "u-alice", "u-bob"
DDL = re.search(
    r"CREATE TABLE IF NOT EXISTS user_memories \(.*?\n\s*\);",
    (Path(__file__).resolve().parents[2] / "utils" / "db" / "db_utils.py").read_text(),
    flags=re.S,
).group(0)


@pytest.fixture
def db(db_session, monkeypatch):
    """A connection to a database made for this test and dropped after it, so
    nothing in the configured database is touched. Every connection the test
    opens goes to it too."""
    name = f"user_memories_test_{uuid.uuid4().hex[:12]}"
    db_session.autocommit = True
    with db_session.cursor() as admin:
        try:
            admin.execute(f'CREATE DATABASE "{name}"')
        except psycopg2.errors.InsufficientPrivilege:
            pytest.skip("the test login may not create a database")
    monkeypatch.setenv("POSTGRES_DB", name)
    conn = _try_postgres_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE users (id VARCHAR(255) PRIMARY KEY, org_id VARCHAR(255))")
            cur.execute(DDL)
            cur.executemany("INSERT INTO users VALUES (%s, %s)", [(ALICE, ORG), (BOB, ORG)])
        conn.commit()
        yield conn
    finally:
        conn.close()
        with db_session.cursor() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _titles(conn, org_id, owner):
    with conn.cursor() as cur:
        return sorted(entry["title"] for entry in personal.list_entries(cur, org_id, owner))


def test_a_note_is_read_only_by_its_owner_in_its_org(db):
    with db.cursor() as cur:
        mine = personal.create_entry(cur, ORG, ALICE, "Style", "Short answers.", edited_by="user")
        personal.create_entry(cur, ORG, BOB, "Style", "Long answers.", edited_by="user")

        assert personal.get_entry(cur, ORG, BOB, entry_id=mine["id"]) is None
        assert personal.get_entry(cur, OTHER_ORG, ALICE, entry_id=mine["id"]) is None
        assert personal.update_entry(cur, ORG, BOB, mine["id"], edited_by="user", content="x") is None
        assert personal.delete_entry(cur, ORG, BOB, mine["id"]) is False
        assert personal.get_entry(cur, ORG, ALICE, title="Style")["content"] == "Short answers."
        with pytest.raises(personal.PersonalMemoryError) as taken:
            personal.create_entry(cur, ORG, ALICE, "Style", "Again.", edited_by="user")
    assert taken.value.code == "conflict"


def test_an_update_changes_the_fields_given_and_cannot_take_a_used_title(db):
    with db.cursor() as cur:
        style = personal.create_entry(cur, ORG, ALICE, "Style", "Short answers.", edited_by="agent")
        personal.create_entry(cur, ORG, ALICE, "Team", "Platform.", edited_by="agent")
        db.commit()

        changed = personal.update_entry(
            cur, ORG, ALICE, style["id"], edited_by="user", title="Tone", description="how to answer"
        )
        assert (changed["title"], changed["description"], changed["last_edited_by"]) == (
            "Tone", "how to answer", "user")
        assert personal.get_entry(cur, ORG, ALICE, title="Tone")["content"] == "Short answers."
        db.commit()

        with pytest.raises(personal.PersonalMemoryError) as taken:
            personal.update_entry(cur, ORG, ALICE, style["id"], edited_by="user", title="Team")
    assert taken.value.code == "conflict"


def test_removing_a_person_removes_their_notes_and_refuses_a_late_write(db):
    with db.cursor() as cur:
        personal.create_entry(cur, ORG, ALICE, "Style", "Short answers.", edited_by="user")
        personal.create_entry(cur, ORG, BOB, "Style", "Long answers.", edited_by="user")
        cur.execute("DELETE FROM users WHERE id = %s", (ALICE,))
        db.commit()

        assert _titles(db, ORG, ALICE) == []
        assert _titles(db, ORG, BOB) == ["Style"]
        # A write that was in flight when the person was removed.
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            personal.create_entry(cur, ORG, ALICE, "Late", "x", edited_by="agent")


def test_notes_follow_the_rule_for_a_persons_own_data_on_a_move(db):
    """Moving and leaving an org act on every table with a user and an org
    column; the notes must be one of them, and go where the person's chats go."""
    with db.cursor() as cur:
        personal.create_entry(cur, ORG, ALICE, "Style", "Short answers.", edited_by="user")
        cur.execute(_USER_SCOPED_TABLES_SQL)
        assert "user_memories" in [row[0] for row in cur.fetchall()]

        migrate_user_to_org(cur, ALICE, OTHER_ORG)

    assert _titles(db, OTHER_ORG, ALICE) == ["Style"]
    assert _titles(db, ORG, ALICE) == []


@contextmanager
def _own_connection():
    conn = _try_postgres_connection()
    try:
        yield conn
    finally:
        conn.close()


def _at_once(count, work):
    """Run ``work(index)`` on ``count`` threads released together; return what each raised."""
    barrier, errors = threading.Barrier(count), [None] * count

    def run(index):
        try:
            barrier.wait(timeout=10)
            work(index)
        except Exception as exc:  # the test reads these
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "a writer is stuck"
    return errors


def test_writes_at_once_cannot_pass_the_entry_limit(db, monkeypatch):
    monkeypatch.setattr(personal, "MAX_ENTRIES", 3)

    def create(index):
        with _own_connection() as conn, conn.cursor() as cur:
            personal.create_entry(cur, ORG, ALICE, f"Note {index}", "x", edited_by="agent")
            time.sleep(0.05)  # uncommitted: without the lock the others count none of it
            conn.commit()

    errors = _at_once(8, create)

    assert len(_titles(db, ORG, ALICE)) == 3
    refused = [error for error in errors if error is not None]
    assert len(refused) == 5
    assert {getattr(error, "code", repr(error)) for error in refused} == {"full"}


@pytest.fixture
def tools(db, monkeypatch):
    """The agent's personal tools, each call on a connection of its own."""
    class _Pool:
        get_admin_connection = staticmethod(_own_connection)

    monkeypatch.setattr(personal, "db_pool", _Pool())
    monkeypatch.setattr(personal, "set_rls_context", lambda *_a, **_k: ORG)
    monkeypatch.setattr(personal, "personal_owner", lambda user_id: user_id)
    return personal


def test_appends_at_once_are_all_kept(db, tools, monkeypatch):
    tools.write_tool(ALICE, "Log", "start")
    update = personal.update_entry

    def slow_update(*args, **kwargs):
        entry = update(*args, **kwargs)
        time.sleep(0.05)  # uncommitted: without the row lock the others append to the old text
        return entry

    monkeypatch.setattr(personal, "update_entry", slow_update)

    errors = _at_once(8, lambda index: tools.append_tool(ALICE, "Log", f"line-{index}"))

    assert errors == [None] * 8
    with db.cursor() as cur:
        content = personal.get_entry(cur, ORG, ALICE, title="Log")["content"]
    assert sorted(content.split("\n")) == sorted(["start", *(f"line-{index}" for index in range(8))])


def test_writes_of_one_new_title_at_once_make_one_note(db, tools, monkeypatch):
    create = personal.create_entry

    def slow_create(*args, **kwargs):
        entry = create(*args, **kwargs)
        time.sleep(0.05)
        return entry

    monkeypatch.setattr(personal, "create_entry", slow_create)
    answers = [None] * 8

    def write(index):
        answers[index] = json.loads(tools.write_tool(ALICE, "Style", f"text-{index}"))["status"]

    assert _at_once(8, write) == [None] * 8
    # The seven that lost are told the note exists, as they would be a moment later.
    assert sorted(answers) == ["already_exists"] * 7 + ["ok"]


def test_what_a_tool_changes_is_there_for_the_next_connection(db, tools):
    def note(title):
        db.rollback()  # a new snapshot
        with db.cursor() as cur:
            entry = personal.get_entry(cur, ORG, ALICE, title=title)
        return entry and entry["content"]

    tools.write_tool(ALICE, "Style", "Short answers.")
    assert note("Style") == "Short answers."
    tools.write_tool(ALICE, "Style", "Long answers.", overwrite=True)
    assert note("Style") == "Long answers."
    tools.edit_tool(ALICE, "Style", "Long", "Brief")
    assert note("Style") == "Brief answers."
    tools.rename_tool(ALICE, "Style", new_title="Tone")
    assert (note("Style"), note("Tone")) == (None, "Brief answers.")
    tools.delete_tool(ALICE, "Tone")
    assert note("Tone") is None


def test_an_edit_takes_what_it_removed_out_of_the_stored_description(db, tools):
    def description(title):
        db.rollback()
        with db.cursor() as cur:
            return personal.get_entry(cur, ORG, ALICE, title=title)["description"]

    assert json.loads(tools.append_tool(ALICE, "Me", "On leave until May."))["status"] == "not_found"
    tools.write_tool(ALICE, "Style", "On leave until May.\nShort answers.", description="On leave until May.")
    tools.edit_tool(ALICE, "Style", "On leave until May.\n", "")
    assert description("Style") is None
    tools.write_tool(ALICE, "Tone", "Long answers.", description="How I like answers")
    tools.write_tool(ALICE, "Tone", "Brief answers.", overwrite=True)
    assert description("Tone") is None


@pytest.mark.parametrize("chat, hers", [
    pytest.param({}, True, id="a-web-chat"),
    pytest.param({"ui_state": "{}"}, True, id="a-web-chat-with-empty-state"),
    pytest.param({"ui_state": "null"}, True, id="a-web-chat-with-no-state"),
    pytest.param({"ui_state": '{"selectedMode": "agent"}'}, True, id="a-web-chat-with-its-settings"),
    pytest.param({"user_id": BOB}, False, id="someone-elses"),
    pytest.param({"incident_id": str(uuid.uuid4())}, False, id="an-incidents"),
    pytest.param({"started_by_aurora": True}, False, id="one-aurora-started"),
    pytest.param({"ui_state": '{"isBackground": true}'}, False, id="a-background-run"),
    pytest.param({"ui_state": '{"isBackground": true, "triggerMetadata": {"source": "text"}}'}, True, id="her-texts"),
    pytest.param({"ui_state": '{"triggerMetadata": {"source": "slack"}}'}, False, id="a-slack-thread"),
    pytest.param({"ui_state": '{"triggerMetadata": {"source": "google_chat"}}'}, False, id="a-google-chat-thread"),
])
def test_only_a_chat_begun_in_the_web_chat_or_by_text_is_a_persons_own(db, tools, chat, hers):
    row = {"id": "chat-1", "user_id": ALICE, "org_id": ORG, "ui_state": "{}", "incident_id": None,
           "started_by_aurora": False, **chat}
    with db.cursor() as cur:
        cur.execute("""CREATE TABLE chat_sessions (id VARCHAR(50) PRIMARY KEY, user_id VARCHAR(1000), org_id VARCHAR(255),
                           ui_state JSONB, incident_id UUID, started_by_aurora BOOLEAN NOT NULL DEFAULT FALSE)""")
        cur.execute("CREATE TABLE incidents (org_id VARCHAR(255), aurora_chat_session_id UUID)")
        cur.execute("CREATE TABLE action_runs (org_id VARCHAR(255), chat_session_id VARCHAR(50))")
        cur.execute(
            "INSERT INTO chat_sessions VALUES (%(id)s, %(user_id)s, %(org_id)s, %(ui_state)s, %(incident_id)s, %(started_by_aurora)s)",
            row,
        )
    db.commit()

    assert personal.own_private_chat(ALICE, "chat-1") is hers
    assert personal.own_private_chat(ALICE, "a-chat-not-saved-yet") is True
