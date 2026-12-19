"""OCI request signing: verify the signature with the public key."""

import base64
import re
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from _oci_helpers import TENANCY, USER, pem, rsa_key
from connectors.oci_connector.signer import signed_get_headers

URL = ("https://identity.us-ashburn-1.oci.oraclecloud.com/20160918/compartments"
       "?compartmentId=ocid1.tenancy.oc1..aaaa&limit=100")
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
KEY_ID = f"{TENANCY}/{USER}/aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99"
_AUTH_RE = re.compile(
    r'^Signature version="1",keyId="(?P<key>[^"]+)",algorithm="rsa-sha256",'
    r'headers="\(request-target\) host date",signature="(?P<sig>[A-Za-z0-9+/=]+)"$'
)


def _sign():
    return signed_get_headers(URL, KEY_ID, pem(rsa_key()), NOW)


def test_header_set_and_authorization_format():
    headers = _sign()
    assert set(headers) == {"date", "host", "authorization"}
    assert headers["date"] == "Wed, 16 Dec 2026 12:00:00 GMT"
    assert headers["host"] == "identity.us-ashburn-1.oci.oraclecloud.com"
    match = _AUTH_RE.match(headers["authorization"])
    assert match
    assert match.group("key") == KEY_ID


def test_signature_verifies_over_the_expected_signing_string():
    headers = _sign()
    expected = (
        "(request-target): get /20160918/compartments?compartmentId=ocid1.tenancy.oc1..aaaa&limit=100\n"
        "host: identity.us-ashburn-1.oci.oraclecloud.com\n"
        "date: Wed, 16 Dec 2026 12:00:00 GMT"
    )
    signature = base64.b64decode(_AUTH_RE.match(headers["authorization"]).group("sig"))
    rsa_key().public_key().verify(signature, expected.encode(), padding.PKCS1v15(), hashes.SHA256())
