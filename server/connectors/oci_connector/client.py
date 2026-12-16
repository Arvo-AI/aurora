"""A minimal, GET-only OCI Identity client for the connect check.

The host is built only from a validated region and the realm's allowlisted
domain (``https://identity.{region}.oci.{domain}``). No argument accepts a URL
or host, which is what keeps a submitted value from steering the signed request
anywhere else. Redirects are never followed and response bodies are never logged.
"""

import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode

from connectors.oci_connector.ocid import Ocid, domain_for_realm, validate_region
from connectors.oci_connector.signer import signed_get_headers
from utils.security.oci_cli_grammar import OCI_REGION

API_BASE_PATH = "/20160918"
TIMEOUT_SECONDS = 10
# For all of one client's requests: the browser gives up on a connect after 30 seconds.
BUDGET_SECONDS = 20
CLOCK_SKEW_LIMIT_SECONDS = 300
MAX_COMPARTMENTS = 100
# A page can come back short of the limit, so one request is not enough.
MAX_COMPARTMENT_PAGES = 10


class OciUnreachable(Exception):
    """The request got no HTTP response: DNS, connection or timeout."""


def default_transport(url: str, headers: dict, timeout: float):
    """GET with TLS verification, a timeout and no redirects."""
    import requests  # lazy: the package must import without requests

    try:
        return requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
    except requests.exceptions.RequestException:
        raise OciUnreachable() from None


class OciIdentityClient:
    def __init__(self, tenancy: Ocid, user: Ocid, region: str, fingerprint: str, private_key_pem: str,
                 *, transport=None, now=None):
        self._tenancy = tenancy.raw
        self._user = user.raw
        self._key_id = f"{tenancy.raw}/{user.raw}/{fingerprint}"
        self._private_key_pem = private_key_pem
        self._host = f"identity.{validate_region(region)}.oci.{domain_for_realm(tenancy.realm)}"
        self._transport = transport or default_transport
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._deadline = time.monotonic() + BUDGET_SECONDS

    def _get(self, path: str, **query):
        """One signed request. Raises OciUnreachable."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise OciUnreachable()
        url = f"https://{self._host}{API_BASE_PATH}{path}"
        if query:
            url += "?" + urlencode(query, quote_via=quote)
        headers = signed_get_headers(url, self._key_id, self._private_key_pem, self._now())
        headers["accept"] = "application/json"
        return self._transport(url, headers, min(TIMEOUT_SECONDS, remaining))

    def _get_list(self, path: str, **query) -> tuple:
        """``(items, next page)`` of a list call, or ``(None, None)`` when it cannot be read."""
        try:
            response = self._get(path, **query)
            data = response.json() if response.status_code == 200 else None
        except Exception:  # unreachable, or a body that is not JSON; never log it
            data = None
        if not isinstance(data, list):
            return None, None
        return [item for item in data if isinstance(item, dict)], response.headers.get("opc-next-page")

    def probe(self):
        """The response to listing the user's own API keys: any status but 401 proves the key."""
        return self._get(f"/users/{quote(self._user, safe='')}/apiKeys")

    def clock_is_off(self, response) -> bool:
        """Whether Oracle's ``Date`` header is far enough from this server's clock to fail signing."""
        try:
            skew = self._now() - parsedate_to_datetime(response.headers.get("date"))
        except (TypeError, ValueError):  # header absent, unreadable or without a zone
            return False
        return abs(skew.total_seconds()) > CLOCK_SKEW_LIMIT_SECONDS

    def subscribed_regions(self) -> list | None:
        """Names of the regions the tenancy is subscribed to, or None when they cannot be listed."""
        regions, _ = self._get_list(f"/tenancies/{quote(self._tenancy, safe='')}/regionSubscriptions")
        if regions is None:
            return None
        return [r["regionName"] for r in regions
                if OCI_REGION.fullmatch(str(r.get("regionName"))) and r.get("status", "READY") == "READY"]

    def compartments(self) -> list | None:
        """Up to MAX_COMPARTMENTS ``{"id", "name"}``, or None when the first page is refused."""
        query = {"compartmentId": self._tenancy, "compartmentIdInSubtree": "true",
                 "accessLevel": "ACCESSIBLE", "lifecycleState": "ACTIVE", "limit": MAX_COMPARTMENTS}
        found = None
        for _ in range(MAX_COMPARTMENT_PAGES):
            items, page = self._get_list("/compartments", **query)
            if items is None:
                break
            found = (found or []) + [{"id": c["id"], "name": c.get("name")}
                                     for c in items if isinstance(c.get("id"), str)]
            if not page or len(found) >= MAX_COMPARTMENTS:
                break
            query["page"] = page
        return found[:MAX_COMPARTMENTS] if found is not None else None
