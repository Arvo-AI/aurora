"""The connect flow against a fake transport: what is stored, what is answered, what is never shown."""

import json
import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
from cryptography.hazmat.primitives import serialization

from _oci_helpers import COMPARTMENT, TENANCY, USER, FakeResponse, FakeTransport, pem, rsa_key
from connectors.oci_connector import service
from connectors.oci_connector.client import OciUnreachable
from connectors.oci_connector.keys import fingerprint_of_public_key

NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
PASSPHRASE = "correct horse battery staple ✓"
FINGERPRINT = fingerprint_of_public_key(rsa_key().public_key())
KEYS_PATH = f"/users/{USER}/apiKeys"
REGIONS_PATH = f"/tenancies/{TENANCY}/regionSubscriptions"
ENCRYPTED = pem(rsa_key(), serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(PASSPHRASE.encode("utf-8")))
SKEWED = {"date": format_datetime(NOW - timedelta(hours=1), usegmt=True)}


def _transport(**routes):
    table = {
        KEYS_PATH: FakeResponse(200, []),
        REGIONS_PATH: FakeResponse(200, [{"regionName": "us-ashburn-1"}, {"regionName": "eu-frankfurt-1"}]),
        "/compartments": FakeResponse(200, [{"id": COMPARTMENT, "name": "prod"}]),
    }
    table.update(routes)
    return FakeTransport(table)


def _connect(transport, **overrides):
    body = {"tenancyOcid": TENANCY, "userOcid": USER, "region": "us-ashburn-1",
            "privateKey": ENCRYPTED, "passphrase": PASSPHRASE, **overrides}
    return service.connect(body, transport=transport, now=lambda: NOW)


def _assert_safe(payload):
    text = json.dumps(payload)
    assert "-----BEGIN" not in text
    assert pem(rsa_key()).splitlines()[1] not in text
    assert json.dumps(PASSPHRASE)[1:-1] not in text


def test_a_proven_key_is_stored_unencrypted_and_never_answered(caplog):
    with caplog.at_level(logging.DEBUG):
        status, payload, blob = _connect(_transport())
    assert status == 200
    stored_key = blob.pop("private_key")
    assert serialization.load_pem_private_key(stored_key.encode(), password=None)
    assert blob == {
        "tenancy_ocid": TENANCY, "user_ocid": USER, "fingerprint": FINGERPRINT, "region": "us-ashburn-1",
        "default_compartment_ocid": TENANCY, "subscribed_regions": ["us-ashburn-1", "eu-frankfurt-1"],
        "compartments": [{"id": COMPARTMENT, "name": "prod"}],
    }
    assert payload == {
        "success": True, "connected": True, "tenancyOcid": TENANCY, "region": "us-ashburn-1",
        "fingerprint": FINGERPRINT, "userOcid": USER, "defaultCompartmentOcid": TENANCY,
        "subscribedRegions": ["us-ashburn-1", "eu-frankfurt-1"], "notes": [],
    }
    assert "-----BEGIN" not in caplog.text
    assert PASSPHRASE not in caplog.text


def test_status_payload_names_its_fields_so_nothing_else_in_the_blob_can_leak():
    blob = _connect(_transport())[2]
    blob["extra_secret"] = "-----BEGIN PRIVATE KEY----- leaked"
    payload = service.status_payload(blob)
    assert payload["connected"] is True
    _assert_safe(payload)
    assert service.status_payload(None) == {"connected": False}


def test_a_supplied_fingerprint_in_any_case_must_be_the_keys():
    assert _connect(_transport(), fingerprint=FINGERPRINT.upper().replace(":", ""))[0] == 200
    status, payload, blob = _connect(_transport(), fingerprint="00:" * 15 + "00")
    assert (status, blob) == (400, None)
    # The typed fingerprint is compared with the key's own, not with anything at Oracle.
    assert "does not match this private key, whose fingerprint is %s" % FINGERPRINT in payload["error"]





@pytest.mark.parametrize("compartment", [COMPARTMENT, TENANCY])
def test_a_default_compartment_is_kept(compartment):
    assert _connect(_transport(), defaultCompartmentOcid=compartment)[2]["default_compartment_ocid"] == compartment


@pytest.mark.parametrize("overrides, phrase", [
    ({"tenancyOcid": USER}, "You pasted a user OCID into Tenancy OCID"),
    ({"tenancyOcid": USER, "userOcid": TENANCY}, "The tenancy and user OCIDs look swapped."),
    ({"tenancyOcid": TENANCY.replace(".oc1.", ".oc99.")}, "realm"),
    ({"userOcid": "ocid1.user.oc2..aaaaaaaaxyz123"}, "The user OCID belongs to realm oc2, but the tenancy is in realm oc1"),
    ({"userOcid": None}, "User OCID is required"),
    ({"region": "IAD"}, "'IAD' is a region key"),
    ({"region": "us-ashburn-1.evil.example"}, "not a valid OCI region identifier"),
    ({"fingerprint": "nope"}, "16 pairs of hex digits"),
    ({"defaultCompartmentOcid": USER}, "You pasted a user OCID into Default compartment OCID"),
    ({"defaultCompartmentOcid": "ocid1.compartment.oc2..aaaaaaaaxyz123"},
     "The compartment OCID belongs to realm oc2"),
    ({"passphrase": None}, "Enter its passphrase"),
    ({"passphrase": "wrong"}, "passphrase does not decrypt"),
    ({"privateKey": ""}, "Paste the private key"),
    ({"privateKey": None}, "Paste the private key"),
    ({"privateKey": ["-----BEGIN PRIVATE KEY-----"]}, "Paste the private key"),
])
def test_a_bad_form_is_a_400_that_sends_nothing_to_oracle(overrides, phrase):
    transport = _transport()
    status, payload, blob = _connect(transport, **overrides)
    assert (status, blob, list(payload)) == (400, None, ["error"])
    assert phrase in payload["error"]
    assert transport.calls == []
    _assert_safe(payload)


@pytest.mark.parametrize("answer, status, error", [
    (FakeResponse(401, {}), 401, service.REJECTED),
    (FakeResponse(401, {}, SKEWED), 401, service.REJECTED + service.CLOCK_SKEW),
    (FakeResponse(429, {}), 429, service.THROTTLED),
    (FakeResponse(503, {}), 502, service.SERVER_ERROR),
    (FakeResponse(302, None, {"location": "https://elsewhere.example/"}), 502, service.SERVER_ERROR),
    (OciUnreachable(), 502, service.UNREACHABLE),
])
def test_a_key_that_is_not_proven_is_not_stored(answer, status, error):
    transport = _transport(**{KEYS_PATH: answer})
    assert _connect(transport) == (status, {"error": error}, None)
    assert len(transport.calls) == 1  # no retry, and no listing with an unproven key


def test_the_messages_say_what_to_check():
    assert "region" in service.UNREACHABLE
    assert "clock" in service.CLOCK_SKEW
    for cause in ("private key", "user OCID and tenancy OCID", "subscribed", "few minutes"):
        assert cause in service.REJECTED


@pytest.mark.parametrize("refused", [FakeResponse(403, {}), FakeResponse(404, {})])
def test_a_user_who_may_list_nothing_still_connects_and_is_told(refused):
    status, payload, blob = _connect(_transport(**{KEYS_PATH: refused, REGIONS_PATH: refused, "/compartments": refused}))
    assert status == 200
    assert payload["notes"] == [service.NO_COMPARTMENTS, service.NO_REGIONS]
    assert (blob["subscribed_regions"], blob["compartments"]) == (["us-ashburn-1"], [])
