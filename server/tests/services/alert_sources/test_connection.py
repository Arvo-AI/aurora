"""Connecting a webhook alert source."""

import pytest

from services.alert_sources import connection

MINTED = connection.WebhookSource(provider="gcpmonitoring", display_name="Google Cloud Monitoring")
SIGNED = connection.WebhookSource(provider="vercel", display_name="Vercel", platform_signs=True)
USER = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def store(monkeypatch):
    saved = {}
    monkeypatch.setattr(connection, "stored", lambda user_id, source: saved.get(source.provider))
    monkeypatch.setattr(connection, "_save",
                        lambda user_id, source, creds: saved.__setitem__(source.provider, dict(creds)) or True)
    return saved


def test_connect_mints_a_secret(store):
    body, code = connection.connect(USER, MINTED)

    assert (code, body["connected"]) == (200, True)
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

    assert (code, body["connected"], saves) == (200, True, [])
    assert body["connectedAt"] == store["gcpmonitoring"]["connected_at"]


def test_rotate_replaces_the_secret(store):
    connection.connect(USER, MINTED)
    old = store["gcpmonitoring"]["webhook_secret"]
    body, code = connection.rotate(USER, MINTED)

    assert code == 200
    assert body["webhookSecret"] == store["gcpmonitoring"]["webhook_secret"] != old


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


def test_status(store):
    assert connection.status(USER, MINTED) == ({"connected": False}, 200)
    connection.connect(USER, MINTED)
    body, _ = connection.status(USER, MINTED)
    assert body["connected"] is True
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
    # Connecting must not mint a new secret over one it could not read.
    saved = []
    monkeypatch.setattr(connection, "_save", lambda *a: saved.append(a) or True)
    for action in (connection.status, connection.connect, connection.rotate):
        assert action(USER, MINTED)[1] == 503
    assert saved == []
