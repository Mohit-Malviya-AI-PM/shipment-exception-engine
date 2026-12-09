"""Talking to flaky external systems: retries with capped exponential backoff and full jitter,
plus a token bucket so we never exceed a carrier's rate limit. Clock, sleep and randomness are
injectable so the behavior is testable without real waiting.
"""
from __future__ import annotations

import random
import time
from typing import Callable, Optional, TypeVar

T = TypeVar("T")


class TransientError(Exception):
    """Safe to retry: timeouts, 429s, 5xx."""


class PermanentError(Exception):
    """Do not retry: 4xx validation errors, auth failures."""


def backoff_delays(attempts: int, base: float = 0.5, cap: float = 8.0, rng: Optional[random.Random] = None):
    rng = rng or random.Random()
    for n in range(attempts - 1):
        yield rng.uniform(0, min(cap, base * (2 ** n)))  # full jitter


def with_retry(fn: Callable[[], T], attempts: int = 5, base: float = 0.5, cap: float = 8.0,
               sleep: Callable[[float], None] = time.sleep, rng: Optional[random.Random] = None) -> T:
    delays = list(backoff_delays(attempts, base, cap, rng))
    for i in range(attempts):
        try:
            return fn()
        except TransientError:
            if i == attempts - 1:
                raise
            sleep(delays[i])
    raise AssertionError("unreachable")


class TokenBucket:
    def __init__(self, rate_per_sec: float, capacity: int, clock: Callable[[], float] = time.monotonic):
        self.rate, self.capacity, self.clock = rate_per_sec, capacity, clock
        self.tokens, self.updated = float(capacity), clock()

    def try_acquire(self, n: int = 1) -> bool:
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False
