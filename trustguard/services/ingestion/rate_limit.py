"""Per-tenant rate limiting.

A fixed one-second window counter in Redis: simple, shared across gateway
workers, and exact enough for its purpose, which is to stop one institution's
runaway integration from degrading the service for the others. The limit comes
from the tenant's plan tier.
"""

from __future__ import annotations

import logging
import time

import redis

log = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, client: "redis.Redis") -> None:
        self._r = client

    def allow(self, tenant_id: str, limit_per_sec: int, now: float | None = None) -> bool:
        window = int(now if now is not None else time.time())
        key = f"tg:{tenant_id}:rl:{window}"
        try:
            pipe = self._r.pipeline(transaction=False)
            pipe.incr(key)
            pipe.expire(key, 3)
            count = pipe.execute()[0]
        except redis.RedisError:
            # Fail open: a limiter outage must not stop transactions from being scored.
            log.exception("rate limiter unavailable; allowing request")
            return True
        return count <= limit_per_sec
