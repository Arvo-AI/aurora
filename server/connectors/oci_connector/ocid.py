"""OCID, region and realm validation for the OCI connector.

OCID syntax (https://docs.oracle.com/en-us/iaas/Content/General/Concepts/identifiers.htm):
``ocid1.<resource type>.<realm>.[region][.future use].<unique id>``.
"""

import re
from dataclasses import dataclass

from connectors.oci_connector.errors import OciInputError
from utils.security.oci_cli_grammar import OCI_REGION

_REGION_KEY_RE = re.compile(r"^[A-Za-z]{3}$")
_OCID_RE = re.compile(
    r"ocid1\.(?P<type>[a-z][a-z0-9]{0,63})\.(?P<realm>oc\d{1,3})"
    r"\.[a-z0-9-]{0,32}(?:\.[a-z0-9-]{0,32})?\.[a-z0-9]{8,128}"
)
_MAX_OCID_LENGTH = 255

# Realm -> second-level domain, from oracle/oci-python-sdk src/oci/regions_definitions.py
# (REALMS). Only realms listed there are accepted.
_REALM_DOMAINS = {
    "oc1": "oraclecloud.com",
    "oc2": "oraclegovcloud.com",
    "oc3": "oraclegovcloud.com",
    "oc4": "oraclegovcloud.uk",
    "oc8": "oraclecloud8.com",
    "oc9": "oraclecloud9.com",
    "oc10": "oraclecloud10.com",
    "oc14": "oraclecloud14.com",
    "oc15": "oraclecloud15.com",
    "oc19": "oraclecloud.eu",
    "oc20": "oraclecloud20.com",
    "oc21": "oraclecloud21.com",
    "oc23": "oraclecloud23.com",
    "oc24": "oraclecloud24.com",
    "oc26": "oraclecloud26.com",
    "oc29": "oraclecloud29.com",
    "oc35": "oraclecloud35.com",
    "oc42": "oraclecloud42.com",
    "oc51": "oraclecloud51.com",
    "oc52": "oraclecloud52.com",
}


@dataclass(frozen=True)
class Ocid:
    raw: str
    realm: str


def _clean(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().strip("\"'").strip()


def parse_ocid(value, label: str, *expected_types: str) -> Ocid:
    """Validate the OCID a user gave for *label* and check its resource type."""
    text = _clean(value)
    if not text:
        raise OciInputError("missing", label=label)
    if text.lower().startswith("ocidv1:"):
        raise OciInputError("ocid_legacy_format", label=label)
    match = _OCID_RE.fullmatch(text) if len(text) <= _MAX_OCID_LENGTH else None
    if not match:
        raise OciInputError("ocid_malformed", label=label, expected=expected_types[0])
    if match["type"] not in expected_types:
        raise OciInputError("ocid_wrong_type", label=label, pasted=match["type"], expected=expected_types[0])
    return Ocid(raw=text, realm=match["realm"])


def validate_region(value) -> str:
    """Return the normalised region identifier (e.g. ``us-ashburn-1``)."""
    text = _clean(value)
    if not text:
        raise OciInputError("missing", label="Region")
    if _REGION_KEY_RE.match(text):
        raise OciInputError("region_key_not_identifier", value=text.upper())
    region = text.lower()
    if not OCI_REGION.fullmatch(region):
        raise OciInputError("region_invalid")
    return region


def domain_for_realm(realm: str) -> str:
    domain = _REALM_DOMAINS.get(realm)
    if not domain:
        raise OciInputError("unsupported_realm", realm=realm)
    return domain
