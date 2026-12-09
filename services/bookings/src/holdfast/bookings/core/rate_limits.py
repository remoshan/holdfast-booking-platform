"""Rate limits, counted in Redis: how often a key, such as an email address or a client's address,
may be used in a window of time.

Each limit is a fixed window. The first hit on a key starts a counter that expires when the window
ends, and every hit until then counts, whether its request succeeds or not. Keys reach Redis only
as a keyed hash, so that it holds no email address or client address, nor anything that a list of
them could be matched against."""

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

REDIS_TIMEOUT = timedelta(seconds=0.5)
"""The longest a hit waits for Redis, connection and every command included."""

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RateLimit:
    name: str
    """Names the limit in Redis's keys and in the log."""
    hits: int
    """How many hits a key may have in a window."""
    window: timedelta
    fails_open: bool
    """Whether a hit that Redis cannot count is let through, rather than refused."""


class UncountedHitError(Exception):
    """Redis could not count a hit on a limit that does not fail open."""


class RateLimiter:
    """Counts hits against rate limits in Redis."""

    def __init__(self, redis_url: str, secret: str) -> None:
        # No retries: a hit that Redis cannot count is decided at once, rather than after a round
        # of backed-off attempts on every request while Redis is away.
        self._redis = Redis.from_url(
            redis_url,
            socket_connect_timeout=REDIS_TIMEOUT.total_seconds(),
            socket_timeout=REDIS_TIMEOUT.total_seconds(),
            retry=Retry(NoBackoff(), retries=0),
        )
        self._key = hmac.digest(secret.encode(), b"holdfast rate-limit keys", "sha256")

    async def hit(self, limit: RateLimit, key: str) -> timedelta | None:
        """Count a hit on the key, and return how long until its window ends if the hit is over
        the limit, or None if it is within it.

        A hit that Redis cannot count in time, because it is away, slow, or busy with others, is
        let through if the limit fails open, and otherwise raises UncountedHitError."""
        hashed = hmac.new(self._key, key.encode(), hashlib.sha256).hexdigest()
        name = f"rate-limit:{limit.name}:{hashed}"
        try:
            async with asyncio.timeout(REDIS_TIMEOUT.total_seconds()):
                async with self._redis.pipeline(transaction=True) as pipeline:
                    pipeline.incr(name)
                    # The window starts at the key's first hit, and no later hit moves its end.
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
                raise UncountedHitError(limit.name) from error
            logger.warning(
                "Redis could not count a hit on the %s limit; letting it through",
                limit.name,
                exc_info=error,
            )
            return None
        if hits <= limit.hits:
            return None
        return timedelta(milliseconds=max(milliseconds_left, 1))

    async def close(self) -> None:
        await self._redis.aclose()
