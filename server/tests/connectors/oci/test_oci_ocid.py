"""OCID, region and realm validation tables."""

import pytest

from _oci_helpers import TENANCY, USER
from connectors.oci_connector.errors import OciInputError
from connectors.oci_connector.ocid import Ocid, domain_for_realm, parse_ocid, validate_region


def _refused(call, *args) -> OciInputError:
    with pytest.raises(OciInputError) as info:
        call(*args)
    return info.value


@pytest.mark.parametrize("value, rtype, realm", [
    (TENANCY, "tenancy", "oc1"),
    ("ocid1.compartment.oc19..aaaaaaaaxyz123", "compartment", "oc19"),
    ("ocid1.instance.oc1.phx.abyhqljrexample", "instance", "oc1"),
    ("ocid1.instance.oc1.us-ashburn-1.futureuse.anuwcljrexample", "instance", "oc1"),
    ("  " + TENANCY + "\n", "tenancy", "oc1"),
    ('"' + TENANCY + '"', "tenancy", "oc1"),
])
def test_valid_ocids(value, rtype, realm):
    assert parse_ocid(value, "Tenancy OCID", rtype) == Ocid(value.strip().strip('"'), realm)


@pytest.mark.parametrize("value, code", [
    ("", "missing"),
    (None, "missing"),
    ("ocidv1:tenancy:oc1:phx:1234567890:aaaaaaaa", "ocid_legacy_format"),
    ("ocid1.tenancy", "ocid_malformed"),
    ("ocid2.tenancy.oc1..aaaaaaaaabc", "ocid_malformed"),
    ("ocid1.tenancy.xx1..aaaaaaaaabc", "ocid_malformed"),
    ("ocid1.tenancy.oc1..AAAA/../x", "ocid_malformed"),
    ("ocid1.tenancy.oc1..aaaaaaaa?x=@evil.example", "ocid_malformed"),
    ("ocid1.tenancy.oc1..short", "ocid_malformed"),
    ("ocid1.tenancy.oc1.a.b.c.aaaaaaaaabc", "ocid_malformed"),
    ("ocid1.tenancy.oc1..aaaaaaaa" + "a" * 300, "ocid_malformed"),
    ("ocid1.tenancy.oc1.phx\n.aaaaaaaaabc", "ocid_malformed"),
    (USER, "ocid_wrong_type"),
])
def test_invalid_ocids(value, code):
    assert _refused(parse_ocid, value, "Tenancy OCID", "tenancy").code == code


def test_a_user_ocid_in_the_tenancy_field_names_both_types():
    message = str(_refused(parse_ocid, USER, "Tenancy OCID", "tenancy"))
    assert "a user OCID into Tenancy OCID" in message
    assert "expects a tenancy OCID" in message


def test_any_of_the_expected_types_is_accepted():
    assert parse_ocid(TENANCY, "Default compartment OCID", "compartment", "tenancy").raw == TENANCY


@pytest.mark.parametrize("value, expected", [
    ("us-ashburn-1", "us-ashburn-1"),
    ("US-Phoenix-1", "us-phoenix-1"),
    (" eu-frankfurt-1 ", "eu-frankfurt-1"),
    ("us-gov-ashburn-1", "us-gov-ashburn-1"),
    ("ap-dcc-canberra-1", "ap-dcc-canberra-1"),
])
def test_valid_regions(value, expected):
    assert validate_region(value) == expected


@pytest.mark.parametrize("value, code", [
    ("", "missing"),
    ("IAD", "region_key_not_identifier"),
    ("phx", "region_key_not_identifier"),
    ("us-ashburn", "region_invalid"),
    ("us-ashburn-\u0661", "region_invalid"),
    ("us-ashburn-1.evil.com", "region_invalid"),
    ("us-ashburn-1/", "region_invalid"),
    ("us-ashburn-1@evil", "region_invalid"),
    ("169.254.169.254", "region_invalid"),
    ("us_ashburn_1", "region_invalid"),
    ("a-b-c-d-e-1", "region_invalid"),
])
def test_invalid_regions(value, code):
    assert _refused(validate_region, value).code == code


def test_a_region_key_is_named_and_the_identifier_form_shown():
    message = str(_refused(validate_region, "iad"))
    assert "'IAD' is a region key" in message
    assert "us-ashburn-1" in message


@pytest.mark.parametrize("realm, domain", [
    ("oc1", "oraclecloud.com"),
    ("oc2", "oraclegovcloud.com"),
    ("oc4", "oraclegovcloud.uk"),
    ("oc19", "oraclecloud.eu"),
])
def test_domain_for_realm(realm, domain):
    assert domain_for_realm(realm) == domain


@pytest.mark.parametrize("realm", ["oc99", "oc5", "", None, "evil.com"])
def test_unknown_realms_are_refused(realm):
    assert _refused(domain_for_realm, realm).code == "unsupported_realm"
