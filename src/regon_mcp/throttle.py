"""Admission control for a public, sign-in-free HTTP deployment.

Without a cap a flood of requests would occupy every worker thread and hammer
GUS from the operator's address, and one greedy client could use up the
allowance of everyone else. Excess calls are refused at once, never queued.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

MAX_CONCURRENT = 8  # lookups served at the same time
RATE = 5.0  # lookups per second, all callers together
PER_CALLER_RATE = 1.0  # lookups per second from one address
_MAX_CALLERS = 10_000  # addresses remembered at once


class TokenBucket:
    """Allows ``rate`` events per second on average, ``burst`` at once."""

    def __init__(self, rate: float, burst: float):
        self.rate = rate
        self.burst = burst
        self.tokens = burst
        self.stamp = time.monotonic()

    def refill(self, now: float) -> None:
        # A bucket can be created a moment after `now` was read; never go backwards.
        elapsed = max(0.0, now - self.stamp)
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.stamp = now

    def is_full_again(self, now: float) -> bool:
        return now - self.stamp >= self.burst / self.rate


class Throttle:
    """N lookups at a time, R per second in total, C per second per caller.

    Callers are told apart by network address. Addresses are held in memory
    only, and dropped once that caller's allowance has refilled.
    """

    def __init__(
        self,
        max_concurrent: int = MAX_CONCURRENT,
        per_second: float = RATE,
        per_caller: float = PER_CALLER_RATE,
        max_callers: int = _MAX_CALLERS,
    ):
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._total = TokenBucket(per_second, burst=max(1.0, 4 * per_second))
        self._per_caller = per_caller
        self._caller_burst = max(1.0, 10 * per_caller)
        self._max_callers = max_callers
        self._callers: dict[str, TokenBucket] = {}
        self._swept = time.monotonic()
        self._lock = threading.Lock()

    def _forget_idle(self, now: float) -> None:
        self._swept = now
        self._callers = {
            who: bucket for who, bucket in self._callers.items() if not bucket.is_full_again(now)
        }

    def _bucket_for(self, caller: str, now: float) -> Optional[TokenBucket]:
        full = len(self._callers) >= self._max_callers
        if full or now - self._swept > self._caller_burst / self._per_caller:
            self._forget_idle(now)
        bucket = self._callers.get(caller)
        if bucket is None:
            if len(self._callers) >= self._max_callers:
                return None  # too many distinct callers to track: shed load
            bucket = self._callers[caller] = TokenBucket(self._per_caller, self._caller_burst)
        bucket.refill(now)
        return bucket

    def acquire(self, caller: Optional[str] = None) -> bool:
        """Take one lookup's worth of allowance; False means "refuse this call"."""
        with self._lock:
            now = time.monotonic()
            self._total.refill(now)
            buckets = [self._total]
            if caller is not None:
                mine = self._bucket_for(caller, now)
                if mine is None:
                    return False
                buckets.append(mine)
            if any(b.tokens < 1 for b in buckets) or not self._slots.acquire(blocking=False):
                return False
            for bucket in buckets:
                bucket.tokens -= 1
            return True

    def release(self) -> None:
        """Give back the concurrency slot taken by a successful ``acquire``."""
        self._slots.release()
