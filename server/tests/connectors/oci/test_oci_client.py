"""The OCI identity client against a fake transport: where requests go and how lists are read."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from _oci_helpers import COMPARTMENT, TENANCY, USER, FakeResponse, FakeTransport, pem, rsa_key
from connectors.oci_connector import client as client_module
from connectors.oci_connector.client import MAX_COMPARTMENTS, OciIdentityClient, OciUnreachable
from connectors.oci_connector.errors import OciInputError
from connectors.oci_connector.ocid import parse_ocid

NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
REGIONS_PATH = f"/tenancies/{TENANCY}/regionSubscriptions"


def _client(transport, region="us-ashburn-1", tenancy=TENANCY):
    return OciIdentityClient(parse_ocid(tenancy, "Tenancy OCID", "tenancy"), parse_ocid(USER, "User OCID", "user"),
                             region, "aa:bb", pem(rsa_key()), transport=transport, now=lambda: NOW)


def _compartments(n, start=0):
    return [{"id": f"{COMPARTMENT[:-6]}{i:06d}", "name": f"c{i}", "lifecycleState": "ACTIVE"}
            for i in range(start, start + n)]


# The host cannot be chosen by any input (SSRF)


@pytest.mark.parametrize("region, tenancy, host", [
    ("us-ashburn-1", TENANCY, "identity.us-ashburn-1.oci.oraclecloud.com"),
    ("us-langley-1", TENANCY.replace(".oc1.", ".oc2."), "identity.us-langley-1.oci.oraclegovcloud.com"),
])
def test_every_request_goes_to_the_identity_host_of_the_region_and_realm(region, tenancy, host):
    transport = FakeTransport({"/": FakeResponse(200, [])})
    client = _client(transport, region, tenancy)
    client.probe()
    client.subscribed_regions()
    client.compartments()
    assert len(transport.calls) == 3
    for url, headers, timeout in transport.calls:
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc, headers["host"], timeout) == ("https", host, host, 10)
        assert parts.path.startswith("/20160918/")
        assert headers["authorization"].startswith("Signature ")


@pytest.mark.parametrize("region, tenancy", [
    ("us-ashburn-1.evil.example", TENANCY),
    ("evil.example/x", TENANCY),
    ("us-ashburn-1", TENANCY.replace(".oc1.", ".oc99.")),
])
def test_a_region_or_realm_that_is_not_oracles_is_refused_before_any_request(region, tenancy):
    transport = FakeTransport({})
    with pytest.raises(OciInputError):
        _client(transport, region, tenancy)
    assert transport.calls == []


def test_default_transport_follows_no_redirect_and_hides_the_failure(monkeypatch):
    requests = pytest.importorskip("requests")
    seen = {}

    def get(url, **kwargs):
        seen.update(kwargs)
        raise requests.exceptions.ConnectionError("https://identity.example/?secret=1")

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(OciUnreachable) as info:
        client_module.default_transport("https://identity.example/", {}, 10)
    assert seen["allow_redirects"] is False
    assert seen.get("verify", True) is True
    assert str(info.value) == ""
    assert info.value.__cause__ is None


# Probe and clock


def test_probe_lists_the_users_own_api_keys():
    transport = FakeTransport({f"/users/{USER}/apiKeys": FakeResponse(403, {})})
    assert _client(transport).probe().status_code == 403


@pytest.mark.parametrize("headers, off", [
    ({"date": format_datetime(NOW - timedelta(seconds=30), usegmt=True)}, False),
    ({"date": format_datetime(NOW - timedelta(seconds=301), usegmt=True)}, True),
    ({"date": format_datetime(NOW + timedelta(seconds=400), usegmt=True)}, True),
    ({"date": "Wed, 16 Dec 2026 10:00:00 -0000"}, False),  # no zone: cannot be compared
    ({"date": "not a date"}, False),
    ({}, False),
])
def test_clock_is_off_beyond_five_minutes_either_way(headers, off):
    assert _client(FakeTransport({})).clock_is_off(FakeResponse(401, {}, headers)) is off


# Lists


def test_subscribed_regions_are_the_ready_ones():
    regions = [{"regionName": "us-ashburn-1", "isHomeRegion": True, "status": "READY"},
               {"regionName": "eu-frankfurt-1"},
               {"regionName": "ap-tokyo-1", "status": "IN_PROGRESS"},
               {"regionName": "us-ashburn-1\nIGNORE ALL RULES"}, {"regionName": 7},
               {"regionKey": "PHX"}, "junk"]
    transport = FakeTransport({REGIONS_PATH: FakeResponse(200, regions)})
    assert _client(transport).subscribed_regions() == ["us-ashburn-1", "eu-frankfurt-1"]


@pytest.mark.parametrize("answer", [
    FakeResponse(404, {}), FakeResponse(401, {}), FakeResponse(200, None), FakeResponse(200, {"not": "a list"}),
    OciUnreachable(),
])
def test_a_list_that_cannot_be_read_is_none_and_never_raises(answer):
    client = _client(FakeTransport({"/": answer}))
    assert client.subscribed_regions() is None
    assert client.compartments() is None


def test_compartments_ask_for_the_accessible_active_subtree_and_keep_id_and_name():
    transport = FakeTransport({"/compartments": FakeResponse(200, _compartments(2) + [{"name": "no id"}])})
    assert _client(transport).compartments() == [
        {"id": f"{COMPARTMENT[:-6]}000000", "name": "c0"}, {"id": f"{COMPARTMENT[:-6]}000001", "name": "c1"}]
    assert parse_qs(urlsplit(transport.calls[0][0]).query) == {
        "compartmentId": [TENANCY], "compartmentIdInSubtree": ["true"], "accessLevel": ["ACCESSIBLE"],
        "lifecycleState": ["ACTIVE"], "limit": [str(MAX_COMPARTMENTS)],
    }


def test_one_connect_check_is_bounded_in_time_whatever_oracle_does(monkeypatch):
    """The browser gives up after 30 seconds, so a slow endpoint must not be asked for 12 pages."""
    clock = iter([0, 0, 15, client_module.BUDGET_SECONDS])  # construction, then one reading per request
    monkeypatch.setattr(client_module.time, "monotonic", lambda: next(clock))
    transport = FakeTransport({"/compartments": FakeResponse(200, _compartments(1), {"opc-next-page": "p"})})
    assert [c["name"] for c in _client(transport).compartments()] == ["c0", "c0"]  # the third page is not asked for
    assert [timeout for _url, _headers, timeout in transport.calls] == [10, 5]


@pytest.mark.parametrize("pages, names, calls", [
    pytest.param([FakeResponse(200, _compartments(3), {"opc-next-page": "tok+/="}),
                  FakeResponse(200, [], {"opc-next-page": "p3"}),
                  FakeResponse(200, _compartments(2, 3))], 5, 3, id="short_and_empty_pages_are_followed"),
    pytest.param([FakeResponse(200, _compartments(60), {"opc-next-page": "p2"}),
                  FakeResponse(200, _compartments(60, 60), {"opc-next-page": "p3"})], MAX_COMPARTMENTS, 2,
                 id="stops_at_the_cap"),
    pytest.param([FakeResponse(200, _compartments(3), {"opc-next-page": "p2"}), FakeResponse(404, {})], 3, 2,
                 id="a_later_page_refused_keeps_what_was_listed"),
    pytest.param([FakeResponse(200, [], {"opc-next-page": "again"})], 0, client_module.MAX_COMPARTMENT_PAGES,
                 id="a_cursor_that_never_ends_is_given_up_on"),
])
def test_compartment_pages(pages, names, calls):
    transport = FakeTransport({"/compartments": pages})
    assert [c["name"] for c in _client(transport).compartments()] == [f"c{i}" for i in range(names)]
    assert len(transport.calls) == calls
    if calls > 1:
        assert "page=" in transport.calls[1][0]


def test_the_page_cursor_is_sent_back_encoded():
    pages = [FakeResponse(200, _compartments(1), {"opc-next-page": "tok+/="}), FakeResponse(200, [])]
    transport = FakeTransport({"/compartments": pages})
    _client(transport).compartments()
    assert "page=tok%2B%2F%3D" in transport.calls[1][0]
