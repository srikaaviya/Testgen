"""Realistic production sample: sliding-window rate limiter, feature flag & cache fallback."""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict, deque
from collections.abc import Callable


class SlidingWindowRateLimiter:
    """In-memory per-client sliding-window rate limiter using monotonic time."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, client_id: str) -> bool:
        if not client_id:
            raise ValueError("client_id is required")
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits[client_id]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        return True


def is_feature_enabled(user_id: str, feature_name: str, rollout_percent: int) -> bool:
    """Deterministic percentage rollout using SHA-256 bucketing (0..99)."""
    if rollout_percent < 0 or rollout_percent > 100:
        raise ValueError("rollout_percent must be between 0 and 100")
    if rollout_percent == 0:
        return False
    if rollout_percent == 100:
        return True
    digest = hashlib.sha256(f"{feature_name}:{user_id}".encode()).hexdigest()
    bucket = int(digest[:8], 16) % 100
    return bucket < rollout_percent


def get_with_cache_fallback(
    cache: dict[str, object],
    key: str,
    loader: Callable[[], object],
) -> tuple[object, bool]:
    """Return (value, cache_hit); populates cache on miss."""
    if key in cache:
        return cache[key], True
    value = loader()
    cache[key] = value
    return value, False
