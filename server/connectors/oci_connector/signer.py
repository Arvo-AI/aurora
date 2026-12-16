"""OCI request signing (draft-cavage HTTP signatures), GET only.

https://docs.oracle.com/en-us/iaas/Content/API/Concepts/signingrequests.htm:
for a request without a body the signing string covers ``(request-target)``,
``host`` and ``date``; the algorithm is RSA-SHA256 (PKCS#1 v1.5); the
Authorization header carries ``keyId="<tenancy>/<user>/<fingerprint>"``.
"""

import base64
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


def signed_get_headers(url: str, key_id: str, private_key_pem: str, now: datetime) -> dict:
    """The ``date``, ``host`` and ``authorization`` headers that sign a GET of *url* at *now* (aware)."""
    parts = urlsplit(url)
    # Host and target are signed exactly as they will be sent.
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    date = format_datetime(now.astimezone(timezone.utc).replace(microsecond=0), usegmt=True)
    message = f"(request-target): get {target}\nhost: {parts.netloc}\ndate: {date}"
    key = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
    signature = base64.b64encode(
        key.sign(message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())).decode("ascii")
    return {
        "date": date,
        "host": parts.netloc,
        "authorization": (f'Signature version="1",keyId="{key_id}",algorithm="rsa-sha256",'
                          f'headers="(request-target) host date",signature="{signature}"'),
    }
