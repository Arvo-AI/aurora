"""The OCI connect flow, without Flask.

The route reads the request, calls ``connect``, stores the blob and returns the
payload. A payload is built from named fields, never from the stored blob as a
whole, so the private key cannot reach a response.
"""

import logging

from connectors.oci_connector.client import OciIdentityClient, OciUnreachable
from connectors.oci_connector.errors import OciInputError
from connectors.oci_connector.keys import load_private_key, normalize_fingerprint
from connectors.oci_connector.ocid import Ocid, parse_ocid, validate_region

logger = logging.getLogger(__name__)

REJECTED = (
    "Oracle Cloud rejected the credentials. Check that:\n"
    "- the private key matches the public key uploaded to the user's API keys;\n"
    "- the user OCID and tenancy OCID are correct and belong together;\n"
    "- the tenancy is subscribed to the selected region (try the home region);\n"
    "- the API key was not added in the last few minutes: a new key takes a while to become active."
)
CLOCK_SKEW = (
    "\nThis server's clock also differs from Oracle's by more than five minutes, which Oracle "
    "rejects. Contact your Aurora administrator."
)
THROTTLED = "Oracle Cloud is rate limiting requests. Try again in a minute."
SERVER_ERROR = "Oracle Cloud returned an error. Try again shortly."
UNREACHABLE = (
    "Oracle Cloud's identity endpoint for this region could not be reached. "
    "Check the region name, then try again."
)
NO_COMPARTMENTS = (
    "The user cannot list compartments, so Aurora knows only the default compartment. "
    "Allow its group to inspect compartments in the tenancy, then connect again."
)
NO_REGIONS = "The user cannot list the tenancy's region subscriptions, so only the selected region is known."


def _filled(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _same_realm(ocid: Ocid, label: str, tenancy: Ocid) -> Ocid:
    if ocid.realm != tenancy.realm:
        raise OciInputError("realm_mismatch", label=label, realm=ocid.realm, tenancy_realm=tenancy.realm)
    return ocid


def status_payload(blob: dict | None) -> dict:
    """What the UI may know about the stored connection."""
    if not blob:
        return {"connected": False}
    return {
        "connected": True,
        "tenancyOcid": blob.get("tenancy_ocid"),
        "region": blob.get("region"),
        "fingerprint": blob.get("fingerprint"),
        "userOcid": blob.get("user_ocid"),
        "defaultCompartmentOcid": blob.get("default_compartment_ocid"),
        "subscribedRegions": blob.get("subscribed_regions") or [],
    }


def _looks_swapped(tenancy, user) -> bool:
    """Whether the tenancy field holds a user OCID and the user field a tenancy OCID."""
    return (isinstance(tenancy, str) and isinstance(user, str)
            and tenancy.strip().startswith("ocid1.user.") and user.strip().startswith("ocid1.tenancy."))


def _validated(body: dict, transport, now) -> tuple:
    """``(client, tenancy, user, region, compartment, key)`` from the form. Raises OciInputError."""
    if _looks_swapped(body.get("tenancyOcid"), body.get("userOcid")):
        raise OciInputError("ocids_swapped")
    tenancy = parse_ocid(body.get("tenancyOcid"), "Tenancy OCID", "tenancy")
    user = _same_realm(parse_ocid(body.get("userOcid"), "User OCID", "user"), "The user OCID", tenancy)
    region = validate_region(body.get("region"))
    compartment = tenancy
    if _filled(body.get("defaultCompartmentOcid")):
        compartment = _same_realm(
            parse_ocid(body["defaultCompartmentOcid"], "Default compartment OCID", "compartment", "tenancy"),
            "The compartment OCID", tenancy)
    private_key, passphrase = body.get("privateKey"), body.get("passphrase")
    key = load_private_key(private_key if isinstance(private_key, str) else "",
                           passphrase if isinstance(passphrase, str) else None)
    fingerprint = body.get("fingerprint")
    if _filled(fingerprint) and normalize_fingerprint(fingerprint) != key.fingerprint:
        raise OciInputError("fingerprint_mismatch", actual=key.fingerprint)
    client = OciIdentityClient(tenancy, user, region, key.fingerprint, key.private_key_pem,
                               transport=transport, now=now)
    return client, tenancy, user, region, compartment, key


def _probe_failure(client) -> tuple | None:
    """``(status code, payload)`` when Oracle did not accept the key, else None."""
    try:
        response = client.probe()
    except OciUnreachable:
        return 502, {"error": UNREACHABLE}
    status = response.status_code
    logger.info("[OCI] connect probe status=%s", status)
    if status == 401:
        return 401, {"error": REJECTED + (CLOCK_SKEW if client.clock_is_off(response) else "")}
    if status == 429:
        return 429, {"error": THROTTLED}
    if status != 200 and not 400 <= status < 500:
        return 502, {"error": SERVER_ERROR}
    # Any other 4xx still proves the signature: the user may lack this one permission.
    return None


def connect(body: dict, *, transport=None, now=None) -> tuple:
    """Validate the form, load the key and prove it against Oracle.

    Returns ``(status code, payload, blob)``. The blob is None unless the key
    was proven; storing it is the caller's job.
    """
    try:
        client, tenancy, user, region, compartment, key = _validated(body, transport, now)
    except OciInputError as refused:
        logger.info("[OCI] connect input refused: %s", refused.code)
        return 400, {"error": refused.message}, None
    failed = _probe_failure(client)
    if failed:
        status, error = failed
        return status, error, None

    regions, compartments = client.subscribed_regions(), client.compartments()
    blob = {
        "tenancy_ocid": tenancy.raw,
        "user_ocid": user.raw,
        "fingerprint": key.fingerprint,
        "region": region,
        "private_key": key.private_key_pem,
        "default_compartment_ocid": compartment.raw,
        "subscribed_regions": regions or [region],
        "compartments": compartments or [],
    }
    notes = [note for missing, note in ((compartments, NO_COMPARTMENTS), (regions, NO_REGIONS))
             if missing is None]
    return 200, {"success": True, **status_payload(blob), "notes": notes}, blob
