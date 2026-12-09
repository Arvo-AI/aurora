"""Failed password sign-ins, counted per account and per address.

A failure is reserved before the password is checked and handed back when the
sign-in succeeds, so requests sent in parallel cannot all pass a limit that is
only charged afterwards.

Failures are counted for the pair (account, address). Someone guessing from
their own address uses up their own allowance, not the account owner's. A
second, higher count across all addresses bounds guessing spread over many of
them; once it is reached, only addresses that have signed in to the account
before may keep trying.

Without a proxy that vouches for the address, every browser sign-in arrives
from the frontend's address and the pair would be the account alone: five wrong
passwords from anyone would keep the owner out. There only the count across
all addresses applies, to everyone.
"""
import hashlib
import logging
import os

from utils.cache.redis_client import get_redis_client

logger = logging.getLogger(__name__)

PAIR_LIMITS = ((300, 5), (3600, 15))   # (window in seconds, failures allowed) per account and address
ACCOUNT_WINDOW = 3600
ACCOUNT_LIMIT = 100                    # failures per account across all addresses
KNOWN_ADDRESS_TTL = 30 * 24 * 3600


class Attempt:
    """One sign-in try. Call failed() or succeeded(); close() hands back a try that did neither."""

    def __init__(self, client=None, account="", address="", vouched=True):
        self._client = client
        self._known_key = f"login:known:{account}:{address}" if vouched else None
        self._counters = [(f"login:fail:{account}:{address}:{window}", window, limit)
                          for window, limit in PAIR_LIMITS] if vouched else []
        self._account_counter = (f"login:fail:{account}:all", ACCOUNT_WINDOW, ACCOUNT_LIMIT)
        self._reserved = False
        self.refused = False
        self.retry_after = 0
        if client is not None:
            self._guard(self._reserve)

    def _guard(self, step):
        # Redis trouble must not stop people signing in. The per-address request limit still applies.
        try:
            step()
        except Exception:
            logger.warning("Sign-in attempt counter unavailable", exc_info=True)
            self.refused = False

    def _count(self, key, window):
        count = self._client.incr(key)
        if count == 1 or self._client.ttl(key) < 0:
            self._client.expire(key, window)
        return count

    def _reserve(self):
        exceeded = [key for key, window, limit in self._counters if self._count(key, window) > limit]
        key, window, limit = self._account_counter
        if self._count(key, window) > limit and not (self._known_key and self._client.exists(self._known_key)):
            exceeded.append(key)
        self._reserved = True
        if exceeded:
            self.retry_after = max(1, max(self._client.ttl(key) for key in exceeded))
            self._release()
            self.refused = True

    def _release(self):
        if self._reserved:
            self._reserved = False
            for key, _, _ in (*self._counters, self._account_counter):
                self._client.decr(key)

    def failed(self):
        """The password was wrong: the reserved failure stays counted."""
        self._reserved = False

    def succeeded(self):
        if self._client is None:
            return
        self._guard(self._release)
        if self._known_key:
            self._guard(lambda: self._client.set(self._known_key, "1", ex=KNOWN_ADDRESS_TTL))

    def close(self):
        if self._client is not None:
            self._guard(self._release)


def begin(email: str, address: str, vouched: bool = True) -> Attempt:
    # Same switch as the request limits, read when called so it follows the environment.
    if os.getenv("RATE_LIMITING_ENABLED", "true").lower() != "true":
        return Attempt()
    client = get_redis_client()
    if client is None:
        return Attempt()
    account = hashlib.sha256(email.encode()).hexdigest()[:32]
    return Attempt(client, account, address, vouched)
