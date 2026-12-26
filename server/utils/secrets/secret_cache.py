"""Redis-based secret caching, shared across all containers.

Entries are encrypted with a key derived from FLASK_SECRET_KEY, which the
containers share and Redis does not hold. Without that key nothing is cached and
every read goes to the secrets backend. An entry this process cannot decrypt
(another key) counts as a miss.

Earlier releases kept plain text under ``secret:<name>``. Encrypted entries have
their own prefix, so during an upgrade or after a rollback an older process
never takes one for the secret itself.
"""
import base64
import hashlib
import hmac
import logging
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from utils.cache.redis_client import get_redis_client

logger = logging.getLogger(__name__)

DEFAULT_SECRET_CACHE_TTL_SECONDS = 300  # 5 minutes - TTL for cached secrets
_PREFIX = "secret:enc:"
_PLAIN_PREFIX = "secret:"  # earlier releases


def _cipher() -> Optional[Fernet]:
    key = os.environ.get("FLASK_SECRET_KEY", "")
    if not key:
        return None
    derived = hmac.new(key.encode(), b"aurora-secret-cache-v1", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def get_cached_secret(secret_name: str) -> Optional[str]:
    """Retrieve a secret from Redis cache."""
    redis_client = get_redis_client()
    cipher = _cipher()
    if not redis_client or not cipher:
        logger.debug("Redis or cache key unavailable, skipping cache lookup")
        return None
    
    try:
        cache_key = f"{_PREFIX}{secret_name}"
        value = redis_client.get(cache_key)
        if value:
            logger.debug(f"  Cache HIT for secret: {secret_name[:60]}...")
        else:
            logger.debug(f"Cache MISS for secret: {secret_name[:60]}...")
            return None
        return cipher.decrypt(value.encode()).decode()
    except InvalidToken:
        logger.debug("Cached secret could not be decrypted, treating as a miss")
        return None
    except Exception as e:
        logger.warning(f"Redis get failed: {e}")
        return None


def update_secret_cache(secret_name: str, secret_value: str, ttl_seconds: Optional[int] = None):
    """Store a secret in Redis cache with TTL."""
    redis_client = get_redis_client()
    cipher = _cipher()
    if not redis_client or not cipher:
        logger.debug("Redis or cache key unavailable, skipping cache update")
        return
    
    try:
        if ttl_seconds is None:
            ttl_seconds = DEFAULT_SECRET_CACHE_TTL_SECONDS
        
        cache_key = f"{_PREFIX}{secret_name}"
        redis_client.setex(cache_key, ttl_seconds, cipher.encrypt(secret_value.encode()).decode())
        redis_client.delete(f"{_PLAIN_PREFIX}{secret_name}")
        logger.info(f"  Cached secret '{secret_name[:60]}...' with TTL {ttl_seconds}s")
    except Exception as e:
        logger.warning(f"Redis set failed: {e}")


def clear_secret_cache(secret_name: Optional[str] = None):
    """Delete a secret from Redis cache."""
    redis_client = get_redis_client()
    if not redis_client:
        logger.warning("Redis unavailable, cannot clear cache")
        return
    
    try:
        if secret_name:
            deleted = redis_client.delete(f"{_PREFIX}{secret_name}", f"{_PLAIN_PREFIX}{secret_name}")
            if deleted:
                logger.info(f"  Cleared cache for secret: {secret_name[:60]}...")
            else:
                logger.debug(f"Secret not in cache (already cleared or never cached)")
        else:
            keys = redis_client.keys("secret:*")
            if keys:
                redis_client.delete(*keys)
                logger.info(f"  Cleared all secret cache entries ({len(keys)} keys)")
            else:
                logger.debug("No secrets to clear from cache")
    except Exception as e:
        logger.error(f"Redis delete failed: {e}")
