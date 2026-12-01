"""Per-principal token-bucket rate limiter."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from rbp_protocol import ErrorCode

from rbp_control.errors import AppError


@dataclass
class _Bucket:
    tokens: float
    last_refill: float


class PrincipalRateLimiter:
    """In-memory per-principal token bucket rate limiter."""

    def __init__(
        self,
        *,
        rate_per_second: float = 50.0,
        burst: int = 100,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate = rate_per_second
        self.burst = float(burst)
        self.clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = asyncio.Lock()

    async def check(self, principal_id: str) -> None:
        """Consume 1 token for principal_id or raise 429 RATE_LIMITED with Retry-After."""
        if self.rate <= 0:
            return
        async with self._lock:
            now = self.clock()
            bucket = self._buckets.get(principal_id)
            if bucket is None:
                bucket = _Bucket(tokens=self.burst, last_refill=now)
                self._buckets[principal_id] = bucket
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(self.burst, bucket.tokens + elapsed * self.rate)
            bucket.last_refill = now
            if bucket.tokens < 1.0:
                wait_seconds = max(1, math.ceil((1.0 - bucket.tokens) / self.rate))
                raise AppError(
                    ErrorCode.RATE_LIMITED,
                    "Rate limit exceeded for principal",
                    retryable=True,
                    details={"retry_after_seconds": wait_seconds},
                    headers={"Retry-After": str(wait_seconds)},
                )
            bucket.tokens -= 1.0
