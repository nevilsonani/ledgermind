"""The AI gateway: the single choke point for every model call.

Nothing in the application calls a provider directly. Routing everything
through one object makes the operational guarantees enforceable in one place:
rate limiting, bounded concurrency, retries with jittered backoff, a circuit
breaker, response caching, and per-tenant cost accounting.

Caching matters twice over here: re-processing the same invoice document (a
retry, a re-run after a correction) is common, and an extraction of identical
document bytes is deterministic -- so caching it is both free correctness and
free money.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import time

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.errors import AIProviderError
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.core.resilience import (
    Bulkhead,
    CircuitBreaker,
    CircuitBreakerConfig,
    Deadline,
    RetryPolicy,
    TokenBucket,
    retry_async,
)
from ledgermind.infrastructure.ai.base import AIProvider, AIRequest, AIResponse, AIUsage
from ledgermind.infrastructure.ai.providers import request_fingerprint

log = get_logger(__name__)


class _TTLCache:
    """Small bounded LRU+TTL cache for AI responses."""

    def __init__(self, max_entries: int = 2000, ttl_seconds: float = 86_400) -> None:
        self._data: OrderedDict[str, tuple[float, AIResponse]] = OrderedDict()
        self._max = max_entries
        self._ttl = ttl_seconds
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> AIResponse | None:
        async with self._lock:
            found = self._data.get(key)
            if not found:
                return None
            expires, value = found
            if expires < time.monotonic():
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    async def set(self, key: str, value: AIResponse) -> None:
        async with self._lock:
            self._data[key] = (time.monotonic() + self._ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)


class AIGateway:
    def __init__(self, provider: AIProvider, settings: Settings, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._provider = provider
        self._settings = settings
        self._cache = _TTLCache() if settings.ai_cache_enabled else None
        self._bucket = TokenBucket("ai", rate_per_second=8.0, clock=clock)
        self._bulkhead = Bulkhead("ai", limit=settings.ai_max_concurrency, acquire_timeout=settings.ai_timeout_seconds)
        self._breaker = CircuitBreaker("ai-provider", CircuitBreakerConfig(failure_ratio=0.6, minimum_calls=6, open_seconds=20.0), clock=clock)
        self._retry = RetryPolicy(max_attempts=settings.ai_max_attempts, base_delay=0.6, max_delay=12.0)
        self._calls = 0
        self._cache_hits = 0
        self._total_cost = Money.zero("USD")
        self._total_usage = AIUsage()
        self._lock = asyncio.Lock()

    @property
    def provider_name(self) -> str:
        return self._provider.name

    @property
    def totals(self) -> dict[str, object]:
        return {
            "provider": self._provider.name,
            "calls": self._calls,
            "cache_hits": self._cache_hits,
            "cost_usd": float(self._total_cost.major),
            "input_tokens": self._total_usage.input_tokens,
            "output_tokens": self._total_usage.output_tokens,
            "breaker": self._breaker.snapshot(),
        }

    async def complete(self, request: AIRequest, *, deadline: Deadline | None = None, use_cache: bool | None = None) -> AIResponse:
        enabled = self._settings.ai_cache_enabled if use_cache is None else use_cache
        key = request_fingerprint(request) if (enabled and self._cache is not None) else None
        if key is not None:
            hit = await self._cache.get(key)
            if hit is not None:
                self._cache_hits += 1
                # A cache hit costs nothing; never double-charge the ledger.
                return AIResponse(text=hit.text, model=hit.model, usage=hit.usage,
                                  cost=Money.zero("USD"), latency_ms=0, cached=True)

        response = await self._execute(request, deadline)
        async with self._lock:
            self._calls += 1
            self._total_cost = self._total_cost + response.cost
            self._total_usage = self._total_usage + response.usage
        if key is not None and response.text:
            await self._cache.set(key, response)
        return response

    async def _execute(self, request: AIRequest, deadline: Deadline | None) -> AIResponse:
        async def attempt(_: int) -> AIResponse:
            # Politeness and fairness gates sit *inside* the retry so a backoff
            # cannot bypass them on the next try.
            await self._bucket.acquire(max_wait=self._settings.ai_timeout_seconds)
            per_call = self._settings.ai_timeout_seconds
            if deadline is not None:
                per_call = deadline.slice(per_call)
                if per_call <= 0:
                    raise AIProviderError("deadline exhausted before AI call")

            async def call() -> AIResponse:
                return await self._bulkhead.run(
                    lambda: asyncio.wait_for(self._provider.complete(request), timeout=per_call)
                )

            try:
                return await self._breaker.call(call)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise AIProviderError("AI call exceeded per-call timeout") from exc

        return await retry_async(attempt, policy=self._retry, deadline=deadline)

    async def aclose(self) -> None:
        await self._provider.aclose()
