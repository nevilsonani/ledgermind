"""Retry, deadlines, circuit breaking and rate limiting.

These guard the boundary with anything we do not control. The behaviours that
matter are the ones that protect the system from a struggling dependency --
and, just as importantly, protect the dependency from us.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from ledgermind.core.errors import (
    AIRateLimitedError,
    AITimeoutError,
    CircuitOpenError,
    IntegrationAuthError,
    IntegrationError,
    ValidationError,
)
from ledgermind.core.resilience import (
    BreakerState,
    CircuitBreaker,
    CircuitBreakerConfig,
    Deadline,
    RetryPolicy,
    TokenBucket,
    retry_async,
)


class FakeClock:
    def __init__(self) -> None:
        self._t = 1_000.0

    def monotonic(self) -> float:
        return self._t

    def now(self):
        from datetime import UTC, datetime

        return datetime.fromtimestamp(self._t, tz=UTC)

    def today(self):
        return self.now().date()

    def advance(self, seconds: float) -> None:
        self._t += seconds


async def no_sleep(_seconds: float) -> None:
    """Collapse the backoff so a retry test runs in microseconds."""
    return None


class TestRetryPolicy:
    def test_delay_grows_geometrically(self):
        policy = RetryPolicy(base_delay=1.0, multiplier=2.0, jitter=False)
        assert [policy.delay_for(n) for n in range(1, 5)] == [1.0, 2.0, 4.0, 8.0]

    def test_delay_is_capped(self):
        # Without a cap, attempt 10 of a 2x curve waits over eight minutes.
        policy = RetryPolicy(base_delay=1.0, multiplier=2.0, max_delay=5.0, jitter=False)
        assert policy.delay_for(10) == 5.0

    def test_jitter_spreads_retries(self):
        """Jitter prevents a thundering herd.

        Without it, every client that failed at the same moment retries at the
        same moment, and a recovering dependency is immediately knocked over
        again by a synchronised wave.
        """
        policy = RetryPolicy(base_delay=1.0, multiplier=2.0, jitter=True)
        rng = random.Random(7)
        delays = {policy.delay_for(3, rng=rng) for _ in range(20)}
        assert len(delays) > 1, "jittered delays should not all be identical"
        assert all(0 < delay <= policy.max_delay for delay in delays)


class TestWithRetry:
    async def test_a_transient_failure_is_retried_and_then_succeeds(self):
        attempts = []

        async def flaky(attempt: int) -> str:
            attempts.append(attempt)
            if len(attempts) < 3:
                raise AITimeoutError("upstream timed out")
            return "ok"

        result = await retry_async(flaky, policy=RetryPolicy(max_attempts=5, jitter=False),
                                  sleep=no_sleep)
        assert result == "ok"
        assert len(attempts) == 3

    async def test_a_permanent_failure_is_not_retried(self):
        """Retrying a 401 just wastes the budget.

        Bad credentials will be bad on the next attempt too, and the retries
        delay the real error reaching someone who can fix it.
        """
        attempts = []

        async def unauthorised(attempt: int) -> str:
            attempts.append(attempt)
            raise IntegrationAuthError("the API key was rejected")

        with pytest.raises(IntegrationAuthError):
            await retry_async(unauthorised, policy=RetryPolicy(max_attempts=5, jitter=False),
                             sleep=no_sleep)
        assert len(attempts) == 1

    async def test_a_domain_validation_error_is_not_retried(self):
        attempts = []

        async def invalid(attempt: int) -> str:
            attempts.append(attempt)
            raise ValidationError("the payload is malformed")

        with pytest.raises(ValidationError):
            await retry_async(invalid, policy=RetryPolicy(max_attempts=4), sleep=no_sleep)
        assert len(attempts) == 1

    async def test_the_attempt_budget_is_finite(self):
        attempts = []

        async def always_failing(attempt: int) -> str:
            attempts.append(attempt)
            raise IntegrationError("upstream is down")

        with pytest.raises(IntegrationError):
            await retry_async(always_failing, policy=RetryPolicy(max_attempts=3, jitter=False),
                             sleep=no_sleep)
        assert len(attempts) == 3

    async def test_the_last_error_is_what_surfaces(self):
        async def failing(attempt: int) -> str:
            raise IntegrationError(f"failure on attempt {attempt}")

        with pytest.raises(IntegrationError, match="attempt 2"):
            await retry_async(failing, policy=RetryPolicy(max_attempts=2, jitter=False),
                             sleep=no_sleep)

    async def test_a_retry_after_hint_is_respected(self):
        """When an upstream says how long to wait, believe it.

        Backing off less than instructed is how a rate limit turns into a ban.
        """
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        state = {"calls": 0}

        async def limited(attempt: int) -> str:
            state["calls"] += 1
            if state["calls"] == 1:
                raise AIRateLimitedError("slow down", retry_after=9.0)
            return "ok"

        result = await retry_async(limited, policy=RetryPolicy(max_attempts=3, base_delay=0.1,
                                                              jitter=False,
                                                              respect_retry_after=True),
                                  sleep=record)
        assert result == "ok"
        assert slept and slept[0] >= 9.0

    async def test_an_expired_deadline_stops_further_attempts(self):
        clock = FakeClock()
        deadline = Deadline(0.0, clock=clock)
        attempts = []

        async def failing(attempt: int) -> str:
            attempts.append(attempt)
            raise IntegrationError("down")

        with pytest.raises(IntegrationError):
            await retry_async(failing, policy=RetryPolicy(max_attempts=10, jitter=False),
                             sleep=no_sleep, deadline=deadline)
        assert len(attempts) == 1, "a blown deadline must not keep retrying"


class TestDeadline:
    def test_remaining_shrinks_as_time_passes(self):
        clock = FakeClock()
        deadline = Deadline(10.0, clock=clock)
        assert deadline.remaining() == pytest.approx(10.0)
        clock.advance(4.0)
        assert deadline.remaining() == pytest.approx(6.0)

    def test_expiry(self):
        clock = FakeClock()
        deadline = Deadline(5.0, clock=clock)
        assert not deadline.expired()
        clock.advance(5.1)
        assert deadline.expired()

    def test_slice_never_exceeds_what_is_left(self):
        # A per-call timeout must not outlive the overall request budget, or a
        # single slow dependency blows the whole deadline.
        clock = FakeClock()
        deadline = Deadline(3.0, clock=clock)
        assert deadline.slice(10.0) <= 3.0
        assert deadline.slice(1.0) == pytest.approx(1.0)


class TestCircuitBreaker:
    def breaker(self, clock: FakeClock, **overrides) -> CircuitBreaker:
        config = CircuitBreakerConfig(**{"failure_ratio": 0.5, "minimum_calls": 4,
                                         "window_seconds": 60.0, "open_seconds": 30.0,
                                         "half_open_max_calls": 2,
                                         "half_open_successes_to_close": 2, **overrides})
        return CircuitBreaker("test-upstream", config, clock=clock)

    async def test_it_starts_closed_and_passes_calls_through(self):
        breaker = self.breaker(FakeClock())
        assert breaker.state is BreakerState.CLOSED
        assert await breaker.call(lambda: _ok("fine")) == "fine"

    async def test_it_opens_after_sustained_failure(self):
        """Opening is what stops us hammering a dependency that is already down.

        Every call we make while it is failing costs latency on our side and
        load on theirs, and delays their recovery.
        """
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(4):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())
        assert breaker.state is BreakerState.OPEN

    async def test_an_open_breaker_fails_fast_without_calling_upstream(self):
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(4):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())

        called = {"count": 0}

        async def should_not_run():
            called["count"] += 1
            return "nope"

        with pytest.raises(CircuitOpenError) as caught:
            await breaker.call(should_not_run)
        assert called["count"] == 0
        assert caught.value.retry_after > 0, "the caller must be told when to come back"

    async def test_it_does_not_open_on_a_handful_of_calls(self):
        # Two failures out of two is 100%, but it is not evidence. Opening on
        # it would make the breaker trip on ordinary noise.
        clock = FakeClock()
        breaker = self.breaker(clock, minimum_calls=8)
        for _ in range(2):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())
        assert breaker.state is BreakerState.CLOSED

    async def test_it_probes_once_the_cool_off_has_passed(self):
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(4):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())
        assert breaker.state is BreakerState.OPEN

        clock.advance(31.0)
        assert await breaker.call(lambda: _ok("probe")) == "probe"
        assert breaker.state is BreakerState.HALF_OPEN

    async def test_enough_successful_probes_close_it(self):
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(4):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())
        clock.advance(31.0)
        for _ in range(2):
            await breaker.call(lambda: _ok("probe"))
        assert breaker.state is BreakerState.CLOSED

    async def test_a_failed_probe_reopens_it_immediately(self):
        # Half-open is a single cautious trial; one failure means the
        # dependency is still unhealthy and the cool-off restarts.
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(4):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())
        clock.advance(31.0)
        with pytest.raises(IntegrationError):
            await breaker.call(lambda: _boom())
        assert breaker.state is BreakerState.OPEN

    async def test_old_failures_age_out_of_the_window(self):
        """The breaker judges recent health, not lifetime history.

        Failures from an hour ago say nothing about now, and counting them
        forever would leave the breaker permanently primed to trip.
        """
        clock = FakeClock()
        breaker = self.breaker(clock, window_seconds=10.0)
        for _ in range(3):
            with pytest.raises(IntegrationError):
                await breaker.call(lambda: _boom())

        clock.advance(11.0)
        for _ in range(4):
            await breaker.call(lambda: _ok("healthy"))
        assert breaker.state is BreakerState.CLOSED

    async def test_a_client_error_does_not_count_against_the_upstream(self):
        """Our own bad request is not their outage.

        Counting 4xx responses as upstream failures would let a buggy caller
        trip the breaker for everyone else.
        """
        clock = FakeClock()
        breaker = self.breaker(clock)
        for _ in range(6):
            with pytest.raises(ValidationError):
                await breaker.call(lambda: _invalid())
        assert breaker.state is BreakerState.CLOSED

    async def test_the_snapshot_is_observable(self):
        breaker = self.breaker(FakeClock())
        snapshot = breaker.snapshot()
        assert snapshot["name"] == "test-upstream"
        assert snapshot["state"] == BreakerState.CLOSED.value


class TestTokenBucket:
    async def test_it_allows_a_burst_up_to_capacity(self):
        clock = FakeClock()
        bucket = TokenBucket("ai", rate_per_second=1.0, capacity=5.0, clock=clock)
        for _ in range(5):
            assert await bucket.try_acquire() == 0.0

    async def test_it_reports_how_long_to_wait_once_drained(self):
        clock = FakeClock()
        bucket = TokenBucket("ai", rate_per_second=2.0, capacity=2.0, clock=clock)
        await bucket.try_acquire()
        await bucket.try_acquire()
        wait = await bucket.try_acquire()
        assert wait > 0

    async def test_it_refills_over_time(self):
        clock = FakeClock()
        bucket = TokenBucket("ai", rate_per_second=1.0, capacity=1.0, clock=clock)
        assert await bucket.try_acquire() == 0.0
        assert await bucket.try_acquire() > 0
        clock.advance(1.5)
        assert await bucket.try_acquire() == 0.0

    async def test_concurrent_acquisition_does_not_oversubscribe(self):
        # The bucket is shared across worker tasks, so its arithmetic has to
        # hold under interleaving.
        clock = FakeClock()
        bucket = TokenBucket("ai", rate_per_second=0.0001, capacity=3.0, clock=clock)
        results = await asyncio.gather(*(bucket.try_acquire() for _ in range(10)))
        granted = [r for r in results if r == 0.0]
        assert len(granted) == 3, f"capacity is 3, granted {len(granted)}"


# -- helpers ---------------------------------------------------------------- #
async def _ok(value: str) -> str:
    return value


async def _boom() -> str:
    raise IntegrationError("upstream exploded")


async def _invalid() -> str:
    raise ValidationError("we sent nonsense")
