"""Shared HMAC webhook signature utilities.

Used by Jenkins and CloudBees CI webhook receivers to validate
the ``X-Aurora-Signature`` header sent from Jenkinsfile snippets, and by
receivers of platforms that sign with a digest of their own choosing.
"""

import hashlib
import hmac

SIGNATURE_HEADER = "X-Aurora-Signature"


def verify_webhook_signature(payload_bytes: bytes, signature: str, secret: str, digest: str = "sha256") -> bool:
    """Validate a hex HMAC signature of the raw request body.

    ``digest`` is the platform's choice, not ours: Vercel signs with SHA-1.
    """
    # An empty secret is a key anyone can sign with, and compare_digest raises
    # on a non-ASCII str.
    if not signature or not secret or not signature.isascii():
        return False
    expected = hmac.new(secret.encode(), payload_bytes, getattr(hashlib, digest)).hexdigest()
    return hmac.compare_digest(expected, signature)
