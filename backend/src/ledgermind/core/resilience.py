"""Resilience primitives: retry, circuit breaker, token bucket, bulkhead, deadline.

Written in-house with an injected clock and sleep so backoff and breaker
behaviour are tested deterministically in milliseconds. Ledgermind composes
these at the edges that touch flaky upstreams -- the AI provider and every
external integration (email, Slack, accounting) -- rather than hiding them in a
decorator, so each call site's policy is explicit and reviewable.
"""

from __future__ import annotations

import asyncio
import random
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Awaitable, Callable, Iterable, TypeVar

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.errors import CircuitOpenError, LedgermindError, RateLimitedError
from ledgermind.core.logging import get_logger

T = TypeVar("T")
log = get_logger(__name__)
SleepFn = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 20.0
    multiplier: float = 2.0
    jitter: bool = True
    respect_retry_after: bool = True

    def delay_for(self, attempt: int, *, rng: random.Random | None = None) -> float:
        raw = min(self.max_delay, self.base_delay * (self.multiplier ** max(0, attempt - 1)))
        if not self.jitter:
            return raw
        return (rng or random).uniform(0.0, raw)


def _is_retryable(error: BaseException) -> bool:
    if isinstance(error, LedgermindError):
        return error.retryable
    return isinstance(error, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError))


async def retry_async(
    operation: Callable[[int], Awaitable[T]],
    *,
    policy: RetryPolicy,
    sleep: SleepFn = asyncio.sleep,
    retryable: Callable[[BaseException], bool] = _is_retryable,
    rng: random.Random | None = None,
    deadline: "Deadline | None" = None,
) -> T:
    last: BaseException | None = None
    for attempt in range(1, policy.max_attempts + 1):
        try:
            return await operation(attempt)
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001
            last = error
            if attempt >= policy.max_attempts or not retryable(error):
                raise
            delay = policy.delay_for(attempt, rng=rng)
            hinted = getattr(error, "retry_after", None)
            if policy.respect_retry_after and isinstance(hinted, (int, float)):
                delay = max(delay, min(float(hinted), policy.max_delay))
            if deadline is not None:
                remaining = deadline.remaining()
                if remaining <= 0:
                    raise
                delay = min(delay, remaining)
            log.warning("retrying after failure", extra={
                "attempt": attempt, "max_attempts": policy.max_attempts,
                "delay_seconds": round(delay, 3), "error_type": type(error).__name__,
            })
            await sleep(delay)
    assert last is not None
    raise last


class Deadline:
    __slots__ = ("_clock", "_expires_at", "_total")

    def __init__(self, seconds: float, clock: Clock = SYSTEM_CLOCK) -> None:
        self._clock = clock
        self._total = max(0.0, seconds)
        self._expires_at = clock.monotonic() + self._total

    def remaining(self) -> float:
        return max(0.0, self._expires_at - self._clock.monotonic())

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def slice(self, seconds: float) -> float:
        return max(0.0, min(seconds, self.remaining()))


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(slots=True)
class CircuitBreakerConfig:
    failure_ratio: float = 0.5
    minimum_calls: int = 8
    window_seconds: float = 60.0
    open_seconds: float = 30.0
    half_open_max_calls: int = 3
    half_open_successes_to_close: int = 2


class CircuitBreaker:
    __slots__ = ("name", "config", "_clock", "_events", "_state", "_opened_at", "_half_calls", "_half_ok", "_lock")

    def __init__(self, name: str, config: CircuitBreakerConfig | None = None, clock: Clock = SYSTEM_CLOCK) -> None:
        self.name = name
        self.config = config or CircuitBreakerConfig()
        self._clock = clock
        self._events: deque[tuple[float, bool]] = deque()
        self._state = BreakerState.CLOSED
        self._opened_at = 0.0
        self._half_calls = 0
        self._half_ok = 0
        self._lock = asyncio.Lock()

    @property
    def state(self) -> BreakerState:
        return self._state

    def _prune(self, now: float) -> None:
        cutoff = now - self.config.window_seconds
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def _retry_after(self, now: float) -> float:
        return max(0.0, self._opened_at + self.config.open_seconds - now)

    def snapshot(self) -> dict[str, object]:
        now = self._clock.monotonic()
        self._prune(now)
        total = len(self._events)
        failures = sum(1 for _, ok in self._events if not ok)
        return {
            "name": self.name, "state": str(self._state), "calls": total,
            "failure_ratio": round(failures / total, 3) if total else 0.0,
        }

    async def acquire(self) -> None:
        async with self._lock:
            now = self._clock.monotonic()
            self._prune(now)
            if self._state is BreakerState.OPEN:
                if self._retry_after(now) > 0:
                    raise CircuitOpenError(f"circuit '{self.name}' is open", retry_after=self._retry_after(now),
                                           details={"breaker": self.name})
                self._state = BreakerState.HALF_OPEN
                self._half_calls = 0
                self._half_ok = 0
            if self._state is BreakerState.HALF_OPEN:
                if self._half_calls >= self.config.half_open_max_calls:
                    raise CircuitOpenError(f"circuit '{self.name}' probing", retry_after=1.0, details={"breaker": self.name})
                self._half_calls += 1

    async def record(self, success: bool) -> None:
        async with self._lock:
            now = self._clock.monotonic()
            self._events.append((now, success))
            self._prune(now)
            if self._state is BreakerState.HALF_OPEN:
                if success:
                    self._half_ok += 1
                    if self._half_ok >= self.config.half_open_successes_to_close:
                        self._state = BreakerState.CLOSED
                        self._events.clear()
                else:
                    self._state = BreakerState.OPEN
                    self._opened_at = now
                return
            if self._state is BreakerState.CLOSED and not success:
                total = len(self._events)
                if total >= self.config.minimum_calls:
                    failures = sum(1 for _, ok in self._events if not ok)
                    if failures / total >= self.config.failure_ratio:
                        self._state = BreakerState.OPEN
                        self._opened_at = now
                        log.error("circuit opened", extra={"breaker": self.name})

    async def call(self, operation: Callable[[], Awaitable[T]]) -> T:
        await self.acquire()
        try:
            result = await operation()
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001
            await self.record(not _counts_as_upstream(error))
            raise
        await self.record(True)
        return result


def _counts_as_upstream(error: BaseException) -> bool:
    if isinstance(error, LedgermindError):
        return error.retryable or error.status_code >= 500
    return True


class TokenBucket:
    __slots__ = ("name", "rate", "capacity", "_tokens", "_updated", "_clock", "_lock")

    def __init__(self, name: str, rate_per_second: float, capacity: float | None = None, clock: Clock = SYSTEM_CLOCK) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self.name = name
        self.rate = rate_per_second
        self.capacity = capacity if capacity is not None else max(1.0, rate_per_second)
        self._tokens = self.capacity
        self._clock = clock
        self._updated = clock.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._updated)
        if elapsed:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now

    async def try_acquire(self, cost: float = 1.0) -> float:
        async with self._lock:
            now = self._clock.monotonic()
            self._refill(now)
            if self._tokens >= cost:
                self._tokens -= cost
                return 0.0
            return (cost - self._tokens) / self.rate

    async def acquire(self, cost: float = 1.0, *, sleep: SleepFn = asyncio.sleep, max_wait: float | None = None) -> None:
        waited = 0.0
        while True:
            wait = await self.try_acquire(cost)
            if wait <= 0.0:
                return
            if max_wait is not None and waited + wait > max_wait:
                raise RateLimitedError(f"rate limit '{self.name}'", retry_after=wait, details={"bucket": self.name})
            waited += wait
            await sleep(wait)


class KeyedRateLimiter:
    __slots__ = ("_rate", "_capacity", "_clock", "_buckets", "_max_keys", "_lock")

    def __init__(self, rate_per_second: float, capacity: float | None = None, clock: Clock = SYSTEM_CLOCK, max_keys: int = 50_000) -> None:
        self._rate = rate_per_second
        self._capacity = capacity
        self._clock = clock
        self._buckets: dict[str, TokenBucket] = {}
        self._max_keys = max_keys
        self._lock = asyncio.Lock()

    async def check(self, key: str, cost: float = 1.0) -> float:
        async with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    for _ in range(max(1, self._max_keys // 100)):
                        if self._buckets:
                            self._buckets.pop(next(iter(self._buckets)))
                bucket = TokenBucket(key, self._rate, self._capacity, self._clock)
                self._buckets[key] = bucket
            else:
                self._buckets[key] = self._buckets.pop(key)
        return await bucket.try_acquire(cost)


@dataclass(slots=True)
class Bulkhead:
    name: str
    limit: int
    acquire_timeout: float = 10.0
    _semaphore: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("bulkhead limit must be >= 1")
        self._semaphore = asyncio.Semaphore(self.limit)

    async def run(self, operation: Callable[[], Awaitable[T]]) -> T:
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=self.acquire_timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise RateLimitedError(f"bulkhead '{self.name}' saturated", retry_after=self.acquire_timeout,
                                   details={"bulkhead": self.name}) from exc
        try:
            return await operation()
        finally:
            self._semaphore.release()


async def gather_bounded(operations: Iterable[Callable[[], Awaitable[T]]], *, limit: int, return_exceptions: bool = True) -> list[T | BaseException]:
    ops = list(operations)
    results: list[T | BaseException] = [None] * len(ops)  # type: ignore[list-item]
    semaphore = asyncio.Semaphore(max(1, limit))

    async def run(index: int, operation: Callable[[], Awaitable[T]]) -> None:
        async with semaphore:
            try:
                results[index] = await operation()
            except asyncio.CancelledError:
                raise
            except BaseException as error:  # noqa: BLE001
                if not return_exceptions:
                    raise
                results[index] = error

    async with asyncio.TaskGroup() as group:
        for index, operation in enumerate(ops):
            group.create_task(run(index, operation))
    return results
