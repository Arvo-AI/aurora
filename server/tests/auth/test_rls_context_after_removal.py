"""Work that was running for someone when their account was removed still saves to its organization."""

from unittest.mock import MagicMock

import pytest

from utils.auth import stateless_auth
from utils.auth.stateless_auth import set_rls_context


@pytest.fixture
def accounts(monkeypatch):
    """The users table, as far as the lookup is concerned: user id -> org id."""
    rows = {"u-1": "org-1"}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _sql, params):
            self._row = (rows[params[0]],) if params[0] in rows else None

        def fetchone(self):
            return self._row

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def cursor(self):
            return _Cursor()

    pool = MagicMock()
    pool.get_admin_connection.return_value = _Conn()
    monkeypatch.setattr("utils.db.connection_pool.db_pool", pool)
    monkeypatch.setattr(stateless_auth, "_user_org_cache", {})
    monkeypatch.setattr("utils.cache.redis_client.get_redis_client", lambda: _Redis)
    _Redis.values = {}
    monkeypatch.setattr(stateless_auth, "_background_worker", True)  # as in a Celery worker
    return rows


class _Redis:
    """What the workers share: one process writes, any of them reads."""

    values: dict = {}

    @classmethod
    def setex(cls, key, _ttl, value):
        cls.values[key] = value.encode()

    @classmethod
    def get(cls, key):
        return cls.values.get(key)

    @classmethod
    def delete(cls, key):
        cls.values.pop(key, None)


def _forget_cache():
    # As the five-minute cache expiring, or as another worker process taking over.
    stateless_auth._user_org_cache.clear()


def test_a_removed_users_running_work_keeps_its_organization(accounts):
    cursor, conn = MagicMock(), MagicMock()
    assert set_rls_context(cursor, conn, "u-1") == "org-1"
    del accounts["u-1"]
    _forget_cache()
    assert set_rls_context(cursor, conn, "u-1") == "org-1"
    # The lookup itself still says they have no organization: nothing else is told otherwise.
    assert stateless_auth.get_org_id_for_user("u-1") is None


def test_a_user_no_worker_ever_saw_has_no_organization(accounts):
    assert set_rls_context(MagicMock(), MagicMock(), "u-unknown") is None


def test_the_organization_is_remembered_for_a_few_hours_only(accounts, monkeypatch):
    kept_for = []
    monkeypatch.setattr(_Redis, "setex", classmethod(lambda cls, _key, ttl, _value: kept_for.append(ttl)))
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    assert kept_for == [6 * 3600]


def test_without_redis_a_removed_user_has_no_organization(accounts, monkeypatch):
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    del accounts["u-1"]
    _forget_cache()
    monkeypatch.setattr("utils.cache.redis_client.get_redis_client", lambda: None)
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") is None


def test_a_user_moved_to_another_organization_saves_there(accounts):
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    accounts["u-1"] = "org-2"
    _forget_cache()
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-2"


def test_someone_who_only_left_their_organization_is_not_put_back_in_it(accounts):
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    accounts["u-1"] = None  # the account is there, in no organization
    _forget_cache()
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") is None
    assert stateless_auth.resolve_org_id("u-1") is None


def test_a_lookup_that_failed_is_not_an_account_that_is_gone(accounts, monkeypatch):
    # Someone who moved to another organization must not be filed under the old one.
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    _forget_cache()
    monkeypatch.setattr("utils.db.connection_pool.db_pool.get_admin_connection",
                        MagicMock(side_effect=RuntimeError("no connection")))
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") is None


def test_outside_a_background_worker_a_removed_user_has_no_organization(accounts, monkeypatch):
    # The API and the chat server: nothing there may act for a removed account.
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    del accounts["u-1"]
    _forget_cache()
    monkeypatch.setattr(stateless_auth, "_background_worker", False)
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") is None


def test_the_dispatchers_lookup_finds_it_too(accounts, monkeypatch):
    # Sub-agent findings are filed under the org this lookup returns; with
    # none, they were dropped for an investigation whose owner had been removed.
    monkeypatch.setattr(stateless_auth, "get_org_id_from_request", lambda: None)
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    del accounts["u-1"]
    _forget_cache()
    assert stateless_auth.resolve_org_id("u-1") == "org-1"
    monkeypatch.setattr(stateless_auth, "_background_worker", False)
    assert stateless_auth.resolve_org_id("u-1") is None


def test_any_thread_of_the_worker_finds_it(accounts):
    # An investigation's steps and saves run on other threads than the task's own.
    import threading

    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    del accounts["u-1"]
    _forget_cache()
    found = []
    thread = threading.Thread(target=lambda: found.append(stateless_auth.resolve_org_id("u-1")))
    thread.start()
    thread.join(timeout=10)
    assert found == ["org-1"]


def test_only_a_celery_worker_is_marked_as_one():
    from pathlib import Path

    assert stateless_auth._background_worker is False
    source = (Path(stateless_auth.__file__).resolve().parents[2] / "celery_config.py").read_text()
    assert "stateless_auth._background_worker = True" in source


def test_a_background_investigation_carries_its_organization():
    # Set when the run starts, so no later step has to look the owner up.
    from pathlib import Path

    source = (Path(stateless_auth.__file__).resolve().parents[2] / "chat" / "background" / "task.py").read_text()
    state = source[source.index("        state = State("):]
    assert "org_id=get_org_id_for_user(user_id, fresh=True)," in state[:state.index("messages=[human_message]")]


def test_a_run_queued_for_someone_since_removed_does_not_start(accounts, monkeypatch):
    import ast
    from pathlib import Path

    from chat.background import task

    monkeypatch.setattr(task, "_session_org", lambda *_: "org-1")
    task._refuse_a_removed_owner("u-1", "s-1")  # a member: nothing happens
    del accounts["u-1"]
    with pytest.raises(task.OwnerRemoved, match="has been removed"):
        task._refuse_a_removed_owner("u-1", "s-1")
    # Removed between the guard's reads: the organization is read first, so
    # there is none, and only then is the account asked for.
    order = []
    with monkeypatch.context() as between:
        between.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda user, fresh=False: order.append("org"))
        between.setattr("utils.auth.stateless_auth.account_is_gone", lambda user: order.append("gone") or True)
        with pytest.raises(task.OwnerRemoved, match="has been removed"):
            task._refuse_a_removed_owner("u-1", "s-1")
    assert order == ["org", "gone"]
    # A lookup that fails is not a removal: the run goes on.
    monkeypatch.setattr("utils.db.connection_pool.db_pool.get_admin_connection",
                        MagicMock(side_effect=RuntimeError("no connection")))
    task._refuse_a_removed_owner("u-1", "s-1")

    # Checked inside the run's error handling, before anything acts for the owner.
    tree = ast.parse(Path(task.__file__).read_text(encoding="utf-8"))
    run = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_background_chat")
    guarded = next(n for n in run.body if isinstance(n, ast.Try) and any(
        isinstance(h.type, ast.Name) and h.type.id == "SoftTimeLimitExceeded" for h in n.handlers))
    calls = [c.func.id if isinstance(c.func, ast.Name) else getattr(c.func, "attr", "")
             for stmt in guarded.body for c in ast.walk(stmt) if isinstance(c, ast.Call)]
    assert calls.index("_refuse_a_removed_owner") < calls.index("mark_action_run_started")
    assert calls.index("_refuse_a_removed_owner") < calls.index("run_access")


@pytest.mark.parametrize("session_org, starts", [
    ("org-2", True),             # the chat moved with them
    ("org-1", False),            # seen only by a database user that row security does not bind
    (None, False),               # left behind, or deleted by the move
])
def test_a_run_queued_before_its_owner_moved_does_not_start_in_the_new_organization(
        accounts, monkeypatch, session_org, starts):
    from chat.background import task

    accounts["u-1"] = "org-2"
    asked, lookups = [], []
    # Asked of the account, not of what the worker remembered of where they were.
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user",
                        lambda user, fresh=False: lookups.append(fresh) or accounts[user])
    monkeypatch.setattr(task, "_session_org", lambda session, user, org: asked.append((session, user, org)) or session_org)
    if starts:
        task._refuse_a_removed_owner("u-1", "s-1")
    else:
        with pytest.raises(task.OwnerRemoved, match="no longer in the organization"):
            task._refuse_a_removed_owner("u-1", "s-1")
    assert asked == [("s-1", "u-1", "org-2")]
    assert lookups == [True]


def test_a_chat_that_cannot_be_read_does_not_stop_its_run(accounts, monkeypatch):
    from chat.background import task

    scoped = []
    monkeypatch.setattr(task, "set_rls_context", lambda cursor, conn, user, **kw: scoped.append((user, kw["org_id"])))
    seen = MagicMock()
    cursor = seen.get_admin_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [("org-1",), None]
    monkeypatch.setattr(task, "db_pool", seen)
    assert task._session_org("s-1", "u-1", "org-1") == "org-1"
    assert task._session_org("s-1", "u-1", "org-1") is None
    # Read as the organization the owner is in now: row security hides a chat that is not in it.
    assert scoped == [("u-1", "org-1")] * 2
    assert cursor.execute.call_args.args == ("SELECT org_id FROM chat_sessions WHERE id = %s", ("s-1",))
    seen.get_admin_connection.side_effect = RuntimeError("no connection")
    assert task._session_org("s-1", "u-1", "org-1") is task._UNKNOWN_ORG
    monkeypatch.setattr(task, "_session_org", lambda *_: task._UNKNOWN_ORG)
    task._refuse_a_removed_owner("u-1", "s-1")


def test_someone_removed_right_after_moving_is_not_filed_where_they_came_from(accounts, monkeypatch):
    # Seen in the first organization, moved, and removed from the second before
    # any worker looked them up again: nothing remembered may name the first.
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") == "org-1"
    stateless_auth.forget_org("u-1")  # what a move does
    del accounts["u-1"]
    assert set_rls_context(MagicMock(), MagicMock(), "u-1") is None

    # Redis being away must not stop the move.
    monkeypatch.setattr("utils.cache.redis_client.get_redis_client", MagicMock(side_effect=RuntimeError("down")))
    stateless_auth.forget_org("u-1")


_MOVES = [
    ("routes/org_routes.py", ["row = _transfer_user_to_org(cursor, target_user_id", "_transfer_user_to_org(cursor, user_id, old_org_id, new_org_id"]),
    ("routes/auth_routes.py", ["_hand_over_org_owned(cursor, user_id, existing_org_id)"]),
    # The move is made in a helper; the claim that calls it commits.
    ("services/laptop/accounts.py", ["outcome = _join_unclaimed(cur, user_id"]),
]


@pytest.mark.parametrize("source_file, moves", _MOVES)
def test_every_move_out_of_an_organization_forgets_it_once_committed(source_file, moves):
    # Forgotten before the commit, a lookup made meanwhile would remember the
    # organization they are leaving all over again.
    from pathlib import Path

    source = (Path(stateless_auth.__file__).resolve().parents[2] / source_file).read_text()
    for move in moves:
        after = source[source.index(move):] + "\ndef "  # the last function in a file has none after it
        assert after.index("conn.commit()") < after.index("forget_org(") < after.index("\ndef ")


def test_no_move_out_of_an_organization_is_missing_from_that_list():
    # A new way to move an account must be added above, with its forget_org.
    import re
    from pathlib import Path

    server = Path(stateless_auth.__file__).resolve().parents[2]
    calls = {}
    for path in server.rglob("*.py"):
        if "tests" in path.parts:
            continue
        found = len(re.findall(r"(?<!def )\b(?:_transfer_user_to_org|_hand_over_org_owned)\(", path.read_text(errors="replace")))
        if found:
            calls[str(path.relative_to(server))] = found
    # org_routes: add_member, join_org, and the hand-over inside the transfer itself.
    assert calls == {"routes/org_routes.py": 3, "routes/auth_routes.py": 1, "services/laptop/accounts.py": 1}


def test_a_fresh_lookup_that_fails_leaves_no_remembered_answer(accounts, monkeypatch):
    assert stateless_auth.get_org_id_for_user("u-1") == "org-1"
    monkeypatch.setattr("utils.db.connection_pool.db_pool.get_admin_connection",
                        MagicMock(side_effect=RuntimeError("no connection")))
    assert stateless_auth.get_org_id_for_user("u-1") == "org-1"  # remembered
    assert stateless_auth.get_org_id_for_user("u-1", fresh=True) is None
    assert "u-1" not in stateless_auth._user_org_cache
