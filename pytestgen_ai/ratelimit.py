"""Per-IP sliding-window rate limiter with BYOK (Bring Your Own Key) bypass."""

from __future__ import annotations

import math
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request

DEFAULT_DAILY_LIMIT = 5
DEFAULT_WINDOW_SECONDS = 86_400.0  # 24 hours


@dataclass(frozen=True)
class RateLimitStatus:
    """Snapshot of a client's quota state."""

    allowed: bool
    limit: int
    remaining: int | None
    retry_after_seconds: int = 0
    unlimited: bool = False

    def to_dict(self) -> dict[str, int | bool | None]:
        return {
            "limit": self.limit,
            "remaining": self.remaining,
            "unlimited": self.unlimited,
            "retry_after_seconds": self.retry_after_seconds,
        }


class SlidingWindowQuota:
    """Thread-safe in-memory per-IP sliding-window rate limiter.

    Free visitors receive ``max_requests`` runs per rolling ``window_seconds``
    using the server's LLM key. Visitors who supply their own ``X-LLM-API-Key``
    header bypass the quota completely (unlimited runs).
    """

    def __init__(
        self,
        max_requests: int = DEFAULT_DAILY_LIMIT,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock or time.monotonic
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _retry_after(self, bucket: deque[float], now: float) -> int:
        if not bucket:
            return 0
        remaining_sec = (bucket[0] + self.window_seconds) - now
        return max(1, math.ceil(remaining_sec))

    def peek(self, client_ip: str, has_byok: bool = False) -> RateLimitStatus:
        """Inspect remaining quota without consuming a run."""
        if has_byok:
            return RateLimitStatus(
                allowed=True,
                limit=self.max_requests,
                remaining=None,
                retry_after_seconds=0,
                unlimited=True,
            )

        now = self._clock()
        with self._lock:
            bucket = self._hits[client_ip]
            self._prune(bucket, now)
            used = len(bucket)
            remaining = max(0, self.max_requests - used)
            allowed = used < self.max_requests
            retry_after = 0 if allowed else self._retry_after(bucket, now)
            return RateLimitStatus(
                allowed=allowed,
                limit=self.max_requests,
                remaining=remaining,
                retry_after_seconds=retry_after,
                unlimited=False,
            )

    def check_and_consume(self, client_ip: str, has_byok: bool = False) -> RateLimitStatus:
        """Atomically check quota and record one hit if allowed (unless BYOK)."""
        if has_byok:
            return RateLimitStatus(
                allowed=True,
                limit=self.max_requests,
                remaining=None,
                retry_after_seconds=0,
                unlimited=True,
            )

        now = self._clock()
        with self._lock:
            bucket = self._hits[client_ip]
            self._prune(bucket, now)
            if len(bucket) >= self.max_requests:
                return RateLimitStatus(
                    allowed=False,
                    limit=self.max_requests,
                    remaining=0,
                    retry_after_seconds=self._retry_after(bucket, now),
                    unlimited=False,
                )
            bucket.append(now)
            remaining = max(0, self.max_requests - len(bucket))
            return RateLimitStatus(
                allowed=True,
                limit=self.max_requests,
                remaining=remaining,
                retry_after_seconds=0,
                unlimited=False,
            )

    def reset(self) -> None:
        """Clear all recorded hits (useful for tests)."""
        with self._lock:
            self._hits.clear()


def get_client_ip(request: Request) -> str:
    """Extract the visitor's IP using the proxy-appended right-most X-Forwarded-For entry.

    On Google Cloud Run (and standard reverse proxies), the load balancer appends the
    real client IP to the end of ``X-Forwarded-For``. Taking the last non-empty entry
    prevents callers from spoofing earlier values to bypass per-IP rate limits.
    """
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if parts:
            return parts[-1]

    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()

    if request.client and request.client.host:
        return request.client.host

    return "unknown"


def _parse_positive_int(raw: str | None, default: int) -> int:
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def build_default_quota() -> SlidingWindowQuota:
    """Create the default playground quota configured via optional env vars."""
    limit = _parse_positive_int(os.getenv("PLAYGROUND_DAILY_LIMIT"), DEFAULT_DAILY_LIMIT)
    window = float(
        _parse_positive_int(os.getenv("PLAYGROUND_WINDOW_SECONDS"), int(DEFAULT_WINDOW_SECONDS))
    )
    return SlidingWindowQuota(max_requests=limit, window_seconds=window)
