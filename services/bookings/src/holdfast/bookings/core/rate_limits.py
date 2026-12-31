"""Fixed-window rate limits, counted in Redis.

The first hit on a key starts a counter that expires when the window ends. Every hit counts,
whether or not its request succeeds. Keys are stored as keyed hashes, so that Redis holds no email
or client address, nor anything that a list of them could be matched against.
"""

import asyncio
import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import timedelta

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

# Upper bound on one hit, including connecting and every command.
REDIS_TIMEOUT = timedelta(seconds=0.5)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RateLimit:
    # Identifies the limit in Redis's keys and in the log.
    name: str
    # Hits allowed per key in each window.
    hits: int
    window: timedelta
    # Whether to allow a hit that Redis cannot count, instead of refusing it.
    fails_open: bool


class RateLimiterUnavailableError(Exception):
    """Redis could not count a hit on a limit that does not fail open."""


class RateLimiter:
    """Counts hits against rate limits in Redis."""

    def __init__(self, redis_url: str, secret: str) -> None:
        # No retries: a back-off between attempts would delay every request while Redis is
        # unavailable.
        self._redis = Redis.from_url(
            redis_url,
            socket_connect_timeout=REDIS_TIMEOUT.total_seconds(),
            socket_timeout=REDIS_TIMEOUT.total_seconds(),
            retry=Retry(NoBackoff(), retries=0),
        )
        self._key = hmac.digest(secret.encode(), b"holdfast rate-limit keys", "sha256")

    async def hit(self, limit: RateLimit, key: str) -> timedelta | None:
        """Count a hit on the key, and return the time left in its window if the limit is exceeded.

        Returns None for a hit within the limit. A hit that Redis cannot count in time also returns
        None if the limit fails open, and raises RateLimiterUnavailableError otherwise.
        """
        hashed = hmac.new(self._key, key.encode(), hashlib.sha256).hexdigest()
        name = f"rate-limit:{limit.name}:{hashed}"
        try:
            async with asyncio.timeout(REDIS_TIMEOUT.total_seconds()):
                async with self._redis.pipeline(transaction=True) as pipeline:
                    pipeline.incr(name)
                    # nx=True: only the first hit sets the expiry, so the window is never extended.
                    pipeline.expire(name, limit.window, nx=True)
                    pipeline.pttl(name)
                    hits, _, milliseconds_left = await pipeline.execute()
        except (RedisError, TimeoutError) as error:
            if not limit.fails_open:
                logger.warning(
                    "Redis could not count a hit on the %s limit; refusing it",
                    limit.name,
                    exc_info=error,
                )
                raise RateLimiterUnavailableError(limit.name) from error
            logger.warning(
                "Redis could not count a hit on the %s limit; letting it through",
                limit.name,
                exc_info=error,
            )
            return None
        if hits <= limit.hits:
            return None
        # PTTL can be 0 in the window's last millisecond, which would make Retry-After 0.
        return timedelta(milliseconds=max(milliseconds_left, 1))

    async def close(self) -> None:
        await self._redis.aclose()
