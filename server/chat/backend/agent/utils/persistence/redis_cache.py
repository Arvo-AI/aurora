"""Redis-based deduplication of context saves."""

import logging
import redis
import os

from utils.cache.redis_client import get_redis_ssl_kwargs

logger = logging.getLogger(__name__)


class RedisCache:
    """Handles Redis-based deduplication of context saves."""
    
    def __init__(self):
        """Initialize Redis connection."""
        self.redis_client = None
        self._connect()
        
    def _connect(self):
        """Connect to Redis server."""
        try:
            redis_url = os.getenv('REDIS_URL')
            if not redis_url:
                raise ValueError("REDIS_URL environment variable is not set")
            self.redis_client = redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
                **get_redis_ssl_kwargs()
            )
            # Test connection
            self.redis_client.ping()
            logger.info("✓ Connected to Redis for caching")
        except Exception as e:
            logger.warning(f"Redis connection failed, caching disabled: {e}")
            self.redis_client = None
    
    def check_duplicate_save(self, session_id: str, content_hash: str) -> bool:
        """Check if this exact content was recently saved."""
        if not self.redis_client:
            return False
            
        try:
            cache_key = f"aurora:save_hash:{session_id}"
            last_hash = self.redis_client.get(cache_key)
            
            if last_hash == content_hash:
                logger.debug(f"Duplicate save detected for session {session_id}")
                return True
                
            # Update with new hash (5 minute TTL)
            self.redis_client.setex(cache_key, 300, content_hash)
            return False
            
        except Exception as e:
            logger.debug(f"Duplicate check error: {e}")
            return False
