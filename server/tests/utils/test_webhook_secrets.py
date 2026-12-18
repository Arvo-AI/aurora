"""The shared-secret checks every webhook alert source relies on."""

import base64

import pytest

from utils.web import webhook_secrets as ws

SECRET = "s3cr3t-" + "x" * 30


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_minted_secrets_are_long_and_distinct():
    first, second = ws.new_webhook_secret(), ws.new_webhook_secret()
    assert first != second
    assert len(first) >= 32


@pytest.mark.parametrize("header, expected", [
    ("Bearer abc", "abc"),
    ("bearer abc", "abc"),
    ("Bearer   abc  ", "abc"),
    ("Basic abc", None),
    ("Bearer", None),
    ("", None),
    (None, None),
])
def test_bearer_token(header, expected):
    assert ws.bearer_token(header) == expected


@pytest.mark.parametrize("header, expected", [
    (_basic("aurora", "pw"), "pw"),
    (_basic("", "pw"), "pw"),
    (_basic("aurora", "p:w"), "p:w"),
    ("Basic not-base64!!", None),
    ("Basic " + base64.b64encode(b"no-colon").decode(), None),
    ("Bearer abc", None),
    (None, None),
])
def test_basic_password(header, expected):
    assert ws.basic_password(header) == expected


def test_secret_matches_header_or_bearer():
    assert ws.secret_matches(SECRET, SECRET, None)
    assert ws.secret_matches(SECRET, None, f"Bearer {SECRET}")
    assert not ws.secret_matches(SECRET, "wrong", "Bearer wrong")
    assert not ws.secret_matches(SECRET, None, None)


@pytest.mark.parametrize("stored", [None, ""])
def test_nothing_matches_when_no_secret_is_stored(stored):
    # An empty stored secret must not be matched by an empty header.
    assert not ws.secret_matches(stored, "", "Bearer ")
    assert not ws.secret_matches(stored, None, None)
    assert not ws.basic_auth_matches(stored, _basic("aurora", ""))


def test_basic_auth_matches_on_the_password_alone():
    assert ws.basic_auth_matches(SECRET, _basic("aurora", SECRET))
    assert ws.basic_auth_matches(SECRET, _basic("anything", SECRET))
    assert not ws.basic_auth_matches(SECRET, _basic(SECRET, "wrong"))
    assert not ws.basic_auth_matches(SECRET, f"Bearer {SECRET}")


def test_non_ascii_candidate_is_refused_not_raised():
    assert not ws.secret_matches(SECRET, "sécret", None)


def test_servicenow_still_exports_the_same_helpers():
    from routes.servicenow import webhook_auth

    assert webhook_auth.WEBHOOK_SECRET_HEADER == ws.WEBHOOK_SECRET_HEADER
    assert webhook_auth.secret_matches is ws.secret_matches
