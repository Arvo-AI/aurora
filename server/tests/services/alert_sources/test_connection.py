"""Connecting a webhook alert source."""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from services.alert_sources import connection

MINTED = connection.WebhookSource(provider="gcpmonitoring", display_name="Google Cloud Monitoring")
SIGNED = connection.WebhookSource(provider="vercel", display_name="Vercel", platform_signs=True)
USER = "11111111-2222-3333-4444-555555555555"
REJECTED_AT = datetime(2026, 12, 17, 12, 14, tzinfo=timezone.utc)
EXCLUSIVE = connection.exclusive  # before the autouse fixture replaces it


@pytest.fixture(autouse=True)
def lock(monkeypatch):
    """Stands in for the connection's advisory lock: whether it is held now."""
    held = []

    @contextmanager
    def exclusive(user_id, source):
        assert not held, "the lock is not re-entrant"
        held.append(source.provider)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(connection, "exclusive", exclusive)
    return held


@pytest.fixture
def verified(monkeypatch):
    """Stands in for ``user_tokens.verified_at``: the providers whose mark is set."""
    marks, rejected = set(), {}

    def run(user_id, provider, statement):
        if statement == connection._READ_VERIFIED:
            return 1, (REJECTED_AT if provider in marks else None, rejected.get(provider))
        if statement == connection._SET_REJECTED:
            if provider not in marks:
                rejected[provider] = REJECTED_AT
            return 1, None
        rejected.pop(provider, None)
        if statement == connection._SET_VERIFIED:
            changed = provider not in marks
            marks.add(provider)
            return int(changed), None
        assert statement == connection._CLEAR_VERIFIED
        marks.discard(provider)
        return 1, None

    monkeypatch.setattr(connection, "_verification", run)
    return marks


@pytest.fixture
def store(monkeypatch, verified):
    saved = {}
    monkeypatch.setattr(connection, "_owner_row", lambda user_id, source: None)
    monkeypatch.setattr(connection, "stored", lambda user_id, source: saved.get(source.provider))
    def _store(user_id, source, creds, owner=False):
        saved[source.provider] = dict(creds)
        saved.setdefault("owners", []).append(owner)

    monkeypatch.setattr(connection, "_store", _store)
    return saved


def _deliver(source, store):
    """A request that passed the check against the secret now stored."""
    connection.mark_verified(USER, source, store[source.provider]["webhook_secret"])


def _state(source):
    body, code = connection.status(USER, source)
    assert code == 200
    return body["connected"], body["pending"]


WAITING, CONNECTED, NOT_SET_UP = (False, True), (True, False), (False, False)


def test_a_stored_secret_alone_is_waiting_not_connected(store):
    assert _state(MINTED) == NOT_SET_UP

    body, code = connection.connect(USER, MINTED)

    assert (code, body["connected"], body["pending"]) == (200, False, True)
    assert _state(MINTED) == WAITING


def test_the_first_request_that_passes_the_check_connects(store):
    connection.connect(USER, MINTED)
    _deliver(MINTED, store)

    assert _state(MINTED) == CONNECTED
    assert connection.status(USER, MINTED)[0]["verifiedAt"] == REJECTED_AT.isoformat()
    body, _ = connection.connect(USER, MINTED)
    assert body["connected"] is True


def test_rotating_the_secret_goes_back_to_waiting(store):
    connection.connect(USER, MINTED)
    _deliver(MINTED, store)
    connection.rotate(USER, MINTED)

    assert _state(MINTED) == WAITING


def test_a_replaced_signing_secret_goes_back_to_waiting_and_the_same_one_does_not(store):
    connection.connect(USER, SIGNED, signing_secret="first")
    _deliver(SIGNED, store)

    body, _ = connection.connect(USER, SIGNED, signing_secret="first")
    assert (body["connected"], _state(SIGNED)) == (True, CONNECTED)

    body, _ = connection.connect(USER, SIGNED, signing_secret="second")
    assert (body["connected"], body["pending"], _state(SIGNED)) == (False, True, WAITING)


def test_a_request_checked_against_the_old_secret_does_not_vouch_for_the_new_one(store):
    # It passed the check, then a rotation finished before it was recorded.
    connection.connect(USER, MINTED)
    old = store["gcpmonitoring"]["webhook_secret"]
    connection.rotate(USER, MINTED)

    connection.mark_verified(USER, MINTED, old)

    assert _state(MINTED) == WAITING


def test_a_request_with_the_wrong_secret_is_reported_only_while_waiting(store):
    connection.connect(USER, MINTED)
    connection.note_rejected(USER, MINTED)

    body, _ = connection.status(USER, MINTED)
    assert (body["pending"], body["rejectedAt"]) == (True, REJECTED_AT.isoformat())

    _deliver(MINTED, store)
    connection.note_rejected(USER, MINTED)  # a stranger's request, once connected
    assert "rejectedAt" not in connection.status(USER, MINTED)[0]

    connection.note_rejected(USER, SIGNED)  # no connection at all
    assert connection.status(USER, SIGNED)[0] == {"connected": False, "pending": False}


def test_a_new_secret_forgets_the_old_rejection(store):
    connection.connect(USER, MINTED)
    connection.note_rejected(USER, MINTED)
    connection.rotate(USER, MINTED)

    assert "rejectedAt" not in connection.status(USER, MINTED)[0]


def test_a_rejection_that_cannot_be_saved_changes_nothing(monkeypatch):
    def down(*args):
        raise RuntimeError("database down")

    monkeypatch.setattr(connection, "_verification", down)

    connection.note_rejected(USER, MINTED)  # does not raise


def test_a_first_delivery_does_not_connect_when_the_secret_cannot_be_read_back(store, verified, monkeypatch):
    connection.connect(USER, MINTED)
    secret = store["gcpmonitoring"]["webhook_secret"]

    def sealed(user_id, source):
        raise connection.StoreUnavailable("vault sealed")

    monkeypatch.setattr(connection, "stored", sealed)
    connection.mark_verified(USER, MINTED, secret)

    assert "gcpmonitoring" not in verified


class _Pool:
    """The admin connection `_verification` opens, with what it ran."""

    def __init__(self):
        self.cursor = MagicMock(description=None, rowcount=1)
        self.conn = MagicMock()
        self.conn.cursor.return_value.__enter__.return_value = self.cursor
        self.get_admin_connection = MagicMock()
        self.get_admin_connection.return_value.__enter__.return_value = self.conn


@pytest.mark.parametrize("org, ran", [("org-a", True), (None, False)])
def test_the_mark_is_read_and_written_under_the_users_org(monkeypatch, org, ran):
    import utils.auth.stateless_auth as stateless_auth
    import utils.db.connection_pool as connection_pool

    pool = _Pool()
    monkeypatch.setattr(connection_pool, "db_pool", pool)
    monkeypatch.setattr(stateless_auth, "set_rls_context", lambda cursor, conn, user_id, **kw: org)

    result = connection._verification(USER, "gcpmonitoring", connection._SET_VERIFIED)

    assert result == ((1, None) if ran else (0, None))
    assert pool.cursor.execute.call_args_list == (
        [((connection._SET_VERIFIED, ("org-a", "gcpmonitoring")),)] if ran else [])
    assert pool.conn.commit.called is ran


def test_a_delivery_is_accepted_when_the_mark_cannot_be_saved(store, monkeypatch):
    def down(*args):
        raise RuntimeError("database down")

    connection.connect(USER, MINTED)
    monkeypatch.setattr(connection, "_verification", down)

    connection.mark_verified(USER, MINTED, store["gcpmonitoring"]["webhook_secret"])  # does not raise

    assert connection.status(USER, MINTED)[1] == 503


RAILWAY = connection.WebhookSource(provider="railway", display_name="Railway")


@pytest.mark.parametrize("source", [MINTED, SIGNED, RAILWAY])
def test_the_connectors_list_follows_the_same_rule(store, source):
    from routes.connector_status import PROVIDER_CHECKERS

    def listed():
        creds = dict(store.get(source.provider) or {}, _user_id=USER)
        return PROVIDER_CHECKERS[source.provider](creds)["connected"]

    assert listed() is False
    connection.connect(USER, source, signing_secret="pasted")
    assert listed() is False
    _deliver(source, store)
    assert listed() is True


def test_connect_mints_a_secret(store):
    body, code = connection.connect(USER, MINTED)

    assert code == 200
    assert len(store["gcpmonitoring"]["webhook_secret"]) >= 32
    # The secret is shown by the webhook-url route, which needs write permission.
    assert not {"webhook_secret", "webhookSecret"} & set(body)


def test_connecting_again_keeps_the_secret_the_platform_already_sends(store):
    connection.connect(USER, MINTED)
    first = dict(store["gcpmonitoring"])
    connection.connect(USER, MINTED)

    assert store["gcpmonitoring"] == first


def test_connecting_again_writes_nothing(store, monkeypatch):
    # A write that started before a rotation would put the old secret back after it.
    connection.connect(USER, MINTED)
    saves = []
    monkeypatch.setattr(connection, "_save", lambda *args: saves.append(args) or True)

    body, code = connection.connect(USER, MINTED)

    assert (code, body["pending"], saves) == (200, True, [])
    assert body["connectedAt"] == store["gcpmonitoring"]["connected_at"]


def test_rotate_replaces_the_secret(store):
    connection.connect(USER, MINTED)
    old = store["gcpmonitoring"]["webhook_secret"]
    body, code = connection.rotate(USER, MINTED)

    assert code == 200
    assert body["webhookSecret"] == store["gcpmonitoring"]["webhook_secret"] != old
    # Whoever sets the secret is who alerts are investigated as from then on.
    assert store["owners"] == [True, True]


def test_every_change_reads_and_writes_the_connection_under_its_lock(store, lock, vercel, monkeypatch):
    # Each change writes the connection whole: one that read it before another
    # change was written would put back what that change replaced.
    from services.alert_sources import vercel_access

    read, write = connection.stored, connection._store
    seen = []
    monkeypatch.setattr(connection, "stored", lambda *a: seen.append(("read", list(lock))) or read(*a))
    monkeypatch.setattr(connection, "_store", lambda *a, **k: seen.append(("write", list(lock))) or write(*a, **k))
    monkeypatch.setattr("utils.secrets.secret_ref_utils.delete_user_secret",
                        lambda *a: seen.append(("delete", list(lock))) or (True, 1))

    connection.connect(USER, MINTED)
    connection.rotate(USER, MINTED)
    connection.connect(USER, SIGNED, signing_secret="whsec")
    vercel_access.save(USER, SIGNED, "token-1", "my-team")
    vercel_access.remove(USER, SIGNED)
    connection.disconnect(USER, MINTED)

    assert seen
    assert all(held for _, held in seen), seen
    assert {step for step, _ in seen} == {"read", "write", "delete"}


def _redis_lock(monkeypatch, acquired=True):
    import utils.auth.stateless_auth as stateless_auth
    import utils.cache.redis_client as redis_client

    client = MagicMock()
    client.lock.return_value.acquire.return_value = acquired
    monkeypatch.setattr(redis_client, "get_redis_client", lambda: client)
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id, fresh=False: "org-a")
    return client


def test_the_lock_is_the_orgs_and_is_released_whatever_happens(monkeypatch):
    client = _redis_lock(monkeypatch)

    def failing_change():
        with EXCLUSIVE(USER, MINTED):
            raise RuntimeError("the change failed")

    with pytest.raises(RuntimeError):
        failing_change()

    assert client.lock.call_args.args == ("alert_source:org-a:gcpmonitoring:connection",)
    client.lock.return_value.release.assert_called_once()


@pytest.mark.parametrize("down", ["redis", "org"])
def test_no_change_is_made_without_the_lock(monkeypatch, store, down):
    import utils.auth.stateless_auth as stateless_auth
    import utils.cache.redis_client as redis_client

    monkeypatch.setattr(connection, "exclusive", EXCLUSIVE)
    _redis_lock(monkeypatch)
    if down == "redis":
        monkeypatch.setattr(redis_client, "get_redis_client", lambda: None)
    else:
        # A failed lookup reads as no org; keying by the user would not exclude an org-mate.
        monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id, fresh=False: None)

    assert connection.connect(USER, MINTED)[1] == 503
    assert store == {}


def test_a_change_that_cannot_get_the_lock_changes_nothing(monkeypatch, store):
    monkeypatch.setattr(connection, "exclusive", EXCLUSIVE)
    _redis_lock(monkeypatch, acquired=False)

    body, code = connection.connect(USER, MINTED)

    assert code == 409
    assert "in progress" in body["error"]
    assert store == {}


def test_the_owner_is_read_in_the_users_org_and_is_never_the_caller(monkeypatch):
    import utils.auth.stateless_auth as stateless_auth
    import utils.db.connection_pool as connection_pool

    pool = _Pool()
    pool.cursor.fetchone.return_value = ("admin-1", "Ada Admin")
    monkeypatch.setattr(connection_pool, "db_pool", pool)
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id, fresh=False: "org-a")
    monkeypatch.setattr(stateless_auth, "set_rls_context", lambda cursor, conn, user_id, **kw: kw["org_id"])

    assert connection.owner(USER, MINTED) == "admin-1"
    assert pool.cursor.execute.call_args.args == (connection._OWNER_SQL, ("org-a", "gcpmonitoring"))

    pool.cursor.fetchone.return_value = None  # the owner left and nobody has taken over yet
    with pytest.raises(connection.StoreUnavailable):
        connection.owner(USER, MINTED)
    pool.cursor.execute.side_effect = RuntimeError("database down")
    with pytest.raises(connection.StoreUnavailable):
        connection.owner(USER, MINTED)
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id, fresh=False: None)
    with pytest.raises(connection.StoreUnavailable):
        connection.owner(USER, MINTED)


def test_rotate_needs_a_connection(store):
    assert connection.rotate(USER, MINTED)[1] == 400


def test_signed_source_stores_the_pasted_secret_and_replaces_it(store):
    assert connection.connect(USER, SIGNED, signing_secret="  first  ")[1] == 200
    assert store["vercel"]["webhook_secret"] == "first"
    connection.connect(USER, SIGNED, signing_secret="second")
    assert store["vercel"]["webhook_secret"] == "second"


@pytest.mark.parametrize("value", [None, "", "   ", 5, "x" * 513])
def test_signed_source_needs_a_usable_secret(store, value):
    assert connection.connect(USER, SIGNED, signing_secret=value)[1] == 400
    assert "vercel" not in store


def test_signed_source_secret_cannot_be_rotated_by_aurora(store):
    connection.connect(USER, SIGNED, signing_secret="first")
    assert connection.rotate(USER, SIGNED)[1] == 400
    assert store["vercel"]["webhook_secret"] == "first"


def test_status_does_not_carry_the_secret(store):
    connection.connect(USER, MINTED)
    body, _ = connection.status(USER, MINTED)
    assert "webhook_secret" not in str(body)


def test_storage_failure_is_reported(monkeypatch, store):
    monkeypatch.setattr(connection, "_save", lambda *a: False)
    assert connection.connect(USER, MINTED)[1] == 500


@pytest.mark.parametrize("user_id, ok", [
    (USER, True), ("", False), (None, False), ("../x", False), ("a" * 65, False), ("a b", False),
])
def test_valid_user_id(user_id, ok):
    assert connection.valid_user_id(user_id) is ok


def test_webhook_url():
    assert connection.webhook_url("https://api.example.test/", MINTED, USER) == \
        f"https://api.example.test/gcpmonitoring/webhook/{USER}"


class _Stream:
    """A request body that records how much of it was asked for."""

    def __init__(self, body: bytes):
        self.body, self.asked = body, []

    def read(self, size):
        self.asked.append(size)
        return self.body[:size]


def test_oversized_body_is_not_read():
    stream = _Stream(b"")

    assert connection.read_body(connection.MAX_BODY_BYTES + 1, stream) is None
    assert stream.asked == []


def test_body_with_no_declared_length_is_read_only_to_the_limit():
    endless = _Stream(b"x" * (connection.MAX_BODY_BYTES * 3))

    assert connection.read_body(None, endless) is None
    assert endless.asked == [connection.MAX_BODY_BYTES + 1]
    assert connection.read_body(None, _Stream(b"{}")) == b"{}"


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"[1, 2]", b'"text"', b'{"value": NaN}', b'{"value": -Infinity}',
    b"[" * 100_000,
])
def test_json_object_refuses_what_is_not_a_json_object(raw):
    assert connection.json_object(raw) is None


def test_json_object_reads_the_bytes_whatever_the_content_type_said():
    assert connection.json_object(b'{"type": "Deployment.crashed"}') == {"type": "Deployment.crashed"}


def test_an_unreadable_store_is_not_the_same_as_not_connected(monkeypatch):
    import utils.auth.token_management as token_management

    def down(user_id, provider, **kwargs):
        assert kwargs == {"raise_on_error": True}
        raise RuntimeError("vault sealed")

    monkeypatch.setattr(token_management, "get_token_data", down)

    with pytest.raises(connection.StoreUnavailable):
        connection.stored(USER, MINTED)
    monkeypatch.setattr(connection, "_verification", lambda *a: pytest.fail("no secret was read"))
    # Connecting must not mint a new secret over one it could not read.
    saved = []
    monkeypatch.setattr(connection, "_save", lambda *a: saved.append(a) or True)
    for action in (connection.status, connection.connect, connection.rotate):
        assert action(USER, MINTED)[1] == 503
    assert saved == []


# --- the mark itself, on Postgres --------------------------------------------

@pytest.fixture
def tokens(db_session):
    cursor = db_session.cursor()
    cursor.execute("""
        CREATE TEMP TABLE user_tokens (
            org_id VARCHAR(255), provider VARCHAR(50) NOT NULL,
            verified_at TIMESTAMPTZ, rejected_at TIMESTAMPTZ,
            UNIQUE NULLS NOT DISTINCT (org_id, provider)
        ) ON COMMIT DROP
    """)
    cursor.execute("INSERT INTO user_tokens (org_id, provider) VALUES "
                   "('org-a', 'gcpmonitoring'), ('org-a', 'vercel'), ('org-b', 'gcpmonitoring')")
    return cursor


def _marks(cursor):
    cursor.execute("SELECT org_id, provider FROM user_tokens WHERE verified_at IS NOT NULL ORDER BY 1, 2")
    return cursor.fetchall()


def test_pg_only_the_first_verified_delivery_writes(tokens):
    tokens.execute(connection._SET_VERIFIED, ("org-a", "gcpmonitoring"))
    assert tokens.rowcount == 1
    tokens.execute(connection._SET_VERIFIED, ("org-a", "gcpmonitoring"))
    assert tokens.rowcount == 0

    assert _marks(tokens) == [("org-a", "gcpmonitoring")]
    tokens.execute(connection._READ_VERIFIED, ("org-a", "gcpmonitoring"))
    assert tokens.fetchone()[0] is not None
    tokens.execute(connection._READ_VERIFIED, ("org-b", "gcpmonitoring"))
    assert tokens.fetchone() == (None, None)


def test_pg_a_rejection_is_kept_only_while_waiting(tokens):
    row = ("org-a", "gcpmonitoring")
    tokens.execute(connection._SET_REJECTED, row)
    tokens.execute(connection._READ_VERIFIED, row)
    verified_at, rejected_at = tokens.fetchone()
    assert verified_at is None
    assert rejected_at.tzinfo is not None

    tokens.execute(connection._SET_REJECTED, row)
    assert tokens.rowcount == 0  # a second one within the minute writes nothing

    tokens.execute(connection._SET_VERIFIED, row)
    tokens.execute("UPDATE user_tokens SET rejected_at = NULL")
    tokens.execute(connection._SET_REJECTED, row)
    assert tokens.rowcount == 0
    tokens.execute(connection._READ_VERIFIED, row)
    assert tokens.fetchone()[1] is None


def test_pg_clearing_touches_one_source_of_one_org(tokens):
    for row in (("org-a", "gcpmonitoring"), ("org-a", "vercel"), ("org-b", "gcpmonitoring")):
        tokens.execute(connection._SET_VERIFIED, row)

    tokens.execute(connection._CLEAR_VERIFIED, ("org-a", "gcpmonitoring"))

    assert _marks(tokens) == [("org-a", "vercel"), ("org-b", "gcpmonitoring")]


def test_pg_the_owner_is_whoever_connected_it_while_still_in_the_org(db_session):
    cursor = db_session.cursor()
    cursor.execute("CREATE TEMP TABLE users (id VARCHAR(255), org_id VARCHAR(255), name TEXT, email TEXT) ON COMMIT DROP")
    cursor.execute("""CREATE TEMP TABLE user_tokens (user_id VARCHAR(255), org_id VARCHAR(255),
                      provider VARCHAR(50), timestamp TIMESTAMPTZ DEFAULT now()) ON COMMIT DROP""")
    cursor.execute("INSERT INTO users VALUES ('admin', 'org-a', '', 'admin@example.com'), ('mover', 'org-b', 'Mover', NULL)")
    cursor.execute("INSERT INTO user_tokens (user_id, org_id, provider) VALUES "
                   "('admin', 'org-a', 'railway'), ('mover', 'org-a', 'vercel'), ('admin', 'org-a', 'railway_x')")

    cursor.execute(connection._OWNER_SQL, ("org-a", "railway"))
    assert cursor.fetchall() == [("admin", "admin@example.com")]
    cursor.execute(connection._OWNER_SQL, ("org-a", "vercel"))  # moved to org-b
    assert cursor.fetchall() == []
    cursor.execute(connection._OWNER_SQL, ("org-b", "railway"))
    assert cursor.fetchall() == []


# ---- the optional Vercel access token ----


@pytest.fixture
def vercel(monkeypatch, store):
    """Vercel's answer to the token check; the last request made is kept."""
    from services.alert_sources import vercel_access

    asked = {"status": 200}

    def get(url, params, headers, timeout):
        asked.update(url=url, params=params, headers=headers)
        if asked["status"] is None:
            raise vercel_access.requests.ConnectionError("unreachable")
        return MagicMock(status_code=asked["status"])

    monkeypatch.setattr(vercel_access.requests, "get", get)
    monkeypatch.setattr(vercel_access, "_policy_blocks", lambda user_id: asked.get("blocked", False))
    return asked


def _investigation():
    from services.alert_sources import vercel_access

    return connection.status(USER, SIGNED, investigation=vercel_access.investigation)[0]


def test_saving_a_token_keeps_the_signing_secret_and_the_connection(store, vercel):
    from services.alert_sources import vercel_access

    connection.connect(USER, SIGNED, signing_secret="whsec")
    _deliver(SIGNED, store)

    body, code = vercel_access.save(USER, SIGNED, " token-1 ", "acme")

    assert code == 200
    assert body["investigation"] == {"ready": True, "team": "acme"}
    assert store["vercel"]["webhook_secret"] == "whsec"
    assert store["vercel"]["api_token"] == "token-1"
    assert _state(SIGNED) == CONNECTED
    assert "token-1" not in str(body)
    assert "token-1" not in str(_investigation())
    # An editor saving the token does not become who alerts are investigated as.
    assert store["owners"] == [True, False]


def test_the_token_is_checked_by_listing_projects_in_its_team(vercel):
    from services.alert_sources import vercel_access

    vercel_access.save(USER, SIGNED, "token-1", "acme")
    assert vercel["url"] == "https://api.vercel.com/v9/projects"
    assert vercel["params"] == {"limit": 1, "slug": "acme"}
    assert vercel["headers"] == {"Authorization": "Bearer token-1"}

    vercel_access.save(USER, SIGNED, "token-1", "team_abc123")
    assert vercel["params"] == {"limit": 1, "teamId": "team_abc123"}

    vercel_access.save(USER, SIGNED, "token-1")
    assert vercel["params"] == {"limit": 1}

    # Whatever team page was open when the address bar was copied.
    for pasted in ("https://vercel.com/acme/", "vercel.com/acme", "https://vercel.com/acme/web/settings",
                   "https://www.vercel.com/teams/acme/settings?tab=general"):
        vercel_access.save(USER, SIGNED, "token-1", pasted)
        assert vercel["params"] == {"limit": 1, "slug": "acme"}, pasted


@pytest.mark.parametrize("answer,code", [(401, 400), (403, 400), (500, 503), (None, 503)])
def test_a_token_vercel_does_not_accept_is_not_stored(store, vercel, answer, code):
    from services.alert_sources import vercel_access

    connection.connect(USER, SIGNED, signing_secret="whsec")
    vercel["status"] = answer

    body, got = vercel_access.save(USER, SIGNED, "token-1")

    assert got == code
    assert "error" in body
    assert "api_token" not in store["vercel"]


@pytest.mark.parametrize("token,team", [
    ("", None), (None, None), ("two words", None), ("x" * 513, None), ("tok\u00e9n", None), ("tok\ten", None),
    ("token-1", "acme; rm -rf /"), ("token-1", "--token"), ("token-1", "a" * 101),
    ("token-1", "https://vercel.com/acme;x/web"), ("token-1", "https://example.com/acme"),
])
def test_an_unusable_token_or_team_is_refused_before_vercel_is_asked(store, vercel, token, team):
    from services.alert_sources import vercel_access

    assert vercel_access.save(USER, SIGNED, token, team)[1] == 400
    assert "url" not in vercel


def test_a_new_signing_secret_keeps_the_token(store, vercel):
    from services.alert_sources import vercel_access

    connection.connect(USER, SIGNED, signing_secret="whsec")
    vercel_access.save(USER, SIGNED, "token-1", "acme")

    connection.connect(USER, SIGNED, signing_secret="whsec-2")

    assert store["vercel"]["webhook_secret"] == "whsec-2"
    assert store["vercel"]["api_token"] == "token-1"
    assert store["vercel"]["team"] == "acme"
    assert _state(SIGNED) == WAITING
    assert _investigation()["investigation"]["ready"] is True


def test_a_token_save_that_lands_after_a_disconnect_stores_nothing(store, vercel):
    from services.alert_sources import vercel_access

    body, code = vercel_access.save(USER, SIGNED, "token-1", "my-team")

    assert code == 409
    assert "not set up" in body["error"]
    assert store == {}


def test_removing_the_token_keeps_alerts_connected(store, vercel):
    from services.alert_sources import vercel_access

    connection.connect(USER, SIGNED, signing_secret="whsec")
    _deliver(SIGNED, store)
    vercel_access.save(USER, SIGNED, "token-1", "acme")

    body, code = vercel_access.remove(USER, SIGNED)

    assert code == 200
    assert body["investigation"] == {"ready": False}
    assert store["vercel"] == {"webhook_secret": "whsec", "connected_at": store["vercel"]["connected_at"]}
    assert _state(SIGNED) == CONNECTED


def test_a_token_the_command_policy_refuses_is_not_ready(store, vercel):
    from services.alert_sources import vercel_access

    connection.connect(USER, SIGNED, signing_secret="whsec")
    vercel_access.save(USER, SIGNED, "token-1")
    vercel["blocked"] = True

    assert _investigation()["investigation"] == {"ready": False, "team": None, "blockedByPolicy": True}


def test_status_without_a_token_says_alerts_and_investigation_apart(store, vercel):
    connection.connect(USER, SIGNED, signing_secret="whsec")
    _deliver(SIGNED, store)

    body = _investigation()

    assert body["connected"] is True
    assert body["investigation"] == {"ready": False}
    assert connection.status(USER, MINTED, investigation=lambda user_id, creds: {"ready": False})[0] == {
        "connected": False, "pending": False, "investigation": {"ready": False},
    }


def test_nothing_is_stored_when_the_mark_cannot_be_cleared(store, monkeypatch):
    def down(*args):
        raise RuntimeError("database down")

    monkeypatch.setattr(connection, "_verification", down)

    assert connection.connect(USER, MINTED)[1] == 500
    assert "gcpmonitoring" not in store


def test_a_delivery_between_the_clear_and_the_new_secret_does_not_stay_connected(store, verified, monkeypatch):
    connection.connect(USER, SIGNED, signing_secret="whsec")
    keep = connection._store

    def store_after_a_late_delivery(user_id, source, creds):
        verified.add("vercel")  # checked against the old secret, after the first clear
        keep(user_id, source, creds)

    monkeypatch.setattr(connection, "_store", store_after_a_late_delivery)

    connection.connect(USER, SIGNED, signing_secret="whsec-2")

    assert _state(SIGNED) == WAITING


def test_a_cached_block_is_checked_against_the_rules_again(monkeypatch):
    """Another server process may have added the allow rule since this one
    cached the policy; the page must not go back to "blocked"."""
    from services.alert_sources import vercel_access
    from utils.auth import command_policy, stateless_auth

    answers = iter([False, True])
    dropped = []
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(command_policy, "evaluate_command", lambda org, cmd: MagicMock(allowed=next(answers)))
    monkeypatch.setattr(command_policy, "invalidate_cache", dropped.append)

    assert vercel_access._policy_blocks(USER) is False
    assert dropped == ["org-1"]


def test_an_allowed_read_does_not_drop_the_policy_cache(monkeypatch):
    from services.alert_sources import vercel_access
    from utils.auth import command_policy, stateless_auth

    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(command_policy, "evaluate_command", lambda org, cmd: MagicMock(allowed=True))
    monkeypatch.setattr(command_policy, "invalidate_cache", lambda org: pytest.fail("cache dropped"))

    assert vercel_access._policy_blocks(USER) is False


# --- Railway: the optional access token ----------------------------------------

PROJECT_TOKEN = {"projectToken": {"projectId": "prj-1", "project": {"name": "web"}, "environment": {"name": "production"}}}
ACCOUNT_TOKEN = {"apiToken": {"workspaces": [{"name": "Acme"}, {"name": "Side"}]}}


@pytest.fixture
def railway(monkeypatch, store):
    """Railway's answers to the token check, by the header the token came in."""
    from services.alert_sources import railway_api

    asked = {"answers": {}, "requests": [], "timeouts": []}

    def post(url, json, headers, timeout, allow_redirects):
        assert allow_redirects is False  # the token is in a header
        asked["requests"].append((url, json["query"], headers))
        asked["timeouts"].append(timeout)
        answer = asked["answers"].get(next(iter(headers)), {"data": None, "errors": [{"message": "Not Authorized"}]})
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return MagicMock(status_code=answer)
        reply = MagicMock(status_code=200)
        reply.json.return_value = answer
        return reply

    monkeypatch.setattr(railway_api.requests, "post", post)
    return asked


def _railway_investigation():
    from services.alert_sources import railway_access

    return connection.status(USER, RAILWAY, investigation=railway_access.investigation)[0]["investigation"]


def test_a_project_token_is_stored_with_what_it_reaches(store, railway):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    _deliver(RAILWAY, store)
    secret = store["railway"]["webhook_secret"]
    railway["answers"]["Project-Access-Token"] = {"data": PROJECT_TOKEN}

    body, code = railway_access.save(USER, RAILWAY, " token-1 ")

    assert code == 200
    assert body["investigation"] == {"ready": True, "kind": "project", "project": "web", "environment": "production"}
    assert store["railway"]["api_token"] == "token-1"
    assert store["railway"]["token_kind"] == "project"
    assert store["railway"]["project_id"] == "prj-1"
    assert store["railway"]["webhook_secret"] == secret
    assert _state(RAILWAY) == CONNECTED
    assert "token-1" not in str(body)
    # One request: it was accepted as a project token, so it is never sent as a bearer token.
    (url, _, headers), = railway["requests"]
    assert url == "https://backboard.railway.com/graphql/v2"
    assert headers == {"Project-Access-Token": "token-1"}


def test_an_account_or_workspace_token_is_stored_with_its_workspaces(store, railway):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    railway["answers"]["Authorization"] = {"data": ACCOUNT_TOKEN}

    body, code = railway_access.save(USER, RAILWAY, "token-2")

    assert code == 200
    assert body["investigation"] == {"ready": True, "kind": "account", "workspaces": ["Acme", "Side"]}
    assert store["railway"]["token_kind"] == "account"
    assert railway["requests"][-1][2] == {"Authorization": "Bearer token-2"}
    # Both kinds were asked, within the 20 seconds the browser waits.
    assert len(railway["timeouts"]) == 2
    assert sum(railway["timeouts"]) < 20


def test_a_token_of_the_other_kind_replaces_every_field_of_the_first(store, railway):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    railway["answers"]["Project-Access-Token"] = {"data": PROJECT_TOKEN}
    railway_access.save(USER, RAILWAY, "token-1")
    railway["answers"] = {"Authorization": {"data": ACCOUNT_TOKEN}}

    railway_access.save(USER, RAILWAY, "token-2")

    assert store["railway"]["api_token"] == "token-2"
    assert "project_id" not in store["railway"]
    assert "environment" not in store["railway"]
    assert _railway_investigation() == {"ready": True, "kind": "account", "workspaces": ["Acme", "Side"]}


@pytest.mark.parametrize("answers,code", [
    ({}, 400),  # refused as both kinds
    ({"Project-Access-Token": {"data": {"projectToken": None}}}, 400),
    ({"Project-Access-Token": 502}, 503),
    ({"Authorization": 429}, 503),
    ({"Project-Access-Token": __import__("requests").ConnectionError("down")}, 503),
])
def test_a_token_railway_does_not_accept_is_not_stored(store, railway, answers, code):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    railway["answers"] = answers

    body, got = railway_access.save(USER, RAILWAY, "token-1")

    assert got == code
    assert "error" in body
    assert "api_token" not in store["railway"]


@pytest.mark.parametrize("token", ["", None, "two words", "x" * 513, "tokén", "tok\ten", 7])
def test_an_unusable_railway_token_is_refused_before_railway_is_asked(store, railway, token):
    from services.alert_sources import railway_access

    assert railway_access.save(USER, RAILWAY, token)[1] == 400
    assert railway["requests"] == []


def test_rotating_the_railway_secret_keeps_the_token(store, railway):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    railway["answers"]["Project-Access-Token"] = {"data": PROJECT_TOKEN}
    railway_access.save(USER, RAILWAY, "token-1")

    connection.rotate(USER, RAILWAY)

    assert store["railway"]["api_token"] == "token-1"
    assert _railway_investigation()["ready"] is True


def test_removing_the_railway_token_keeps_alerts_connected(store, railway):
    from services.alert_sources import railway_access

    connection.connect(USER, RAILWAY)
    _deliver(RAILWAY, store)
    railway["answers"]["Project-Access-Token"] = {"data": PROJECT_TOKEN}
    railway_access.save(USER, RAILWAY, "token-1")

    body, code = railway_access.remove(USER, RAILWAY)

    assert code == 200
    assert body["investigation"] == {"ready": False}
    assert set(store["railway"]) == {"webhook_secret", "connected_at"}
    assert _state(RAILWAY) == CONNECTED


def test_status_names_whose_access_an_alert_is_investigated_with(store, monkeypatch):
    monkeypatch.setattr(connection, "_owner_row", lambda user_id, source: ("admin-1", "Ada Admin"))
    connection.connect(USER, MINTED)

    body, _ = connection.status(USER, MINTED)
    assert (body["connectedBy"], body["connectedByYou"]) == ("Ada Admin", False)
    monkeypatch.setattr(connection, "_owner_row", lambda user_id, source: (USER, "Ada Admin"))
    assert connection.status(USER, MINTED)[0]["connectedByYou"] is True


def test_status_still_answers_when_the_owner_cannot_be_read(store, monkeypatch):
    def down(user_id, source):
        raise RuntimeError("database down")

    monkeypatch.setattr(connection, "_owner_row", down)
    connection.connect(USER, MINTED)

    body, code = connection.status(USER, MINTED)
    assert code == 200
    assert body["connectedBy"] is None
    assert body["connectedByYou"] is False


def test_the_shared_routes_leave_these_sources_to_the_organization():
    """A member who moves does not take one along, and the generic disconnect route refuses them."""
    from routes import account_management, org_routes

    sources = {"gcpmonitoring", "ocimonitoring", "vercel", "railway", "rootly"}
    assert sources <= set(org_routes._ORG_OWNED_PROVIDERS)
    assert sources <= account_management.OWN_DISCONNECT_ONLY
