"""Shared-secret authentication for the inbound ServiceNow webhook.

The implementation is shared with the other webhooks that authenticate this
way; the names stay importable from here.
"""

from utils.web.webhook_secrets import WEBHOOK_SECRET_HEADER, new_webhook_secret, secret_matches

__all__ = ["WEBHOOK_SECRET_HEADER", "new_webhook_secret", "secret_matches"]
