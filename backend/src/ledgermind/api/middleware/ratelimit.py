"""Token-bucket rate limiting.

Two buckets, because the threats differ. General API traffic is limited
per-principal (or per-IP when unauthenticated) at a generous rate; the auth
endpoints are limited far more tightly per-IP, because that is where password
guessing happens and a legitimate human logs in a handful of times a day.

The state lives in process. That is correct for a single instance and honest
about its limit: behind N replicas each one enforces its own share, so a
horizontal deployment should move the counters to Redis. The ``Limiter``
interface is the seam for that -- nothing above it changes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ledgermind.core.context import current_context
from ledgermind.core.logging import get_logger

log = get_logger(__name__)

_AUTH_PATHS = ("/api/v1/auth/login", "/api/v1/auth/register", "/api/v1/auth/refresh",
               "/api/v1/auth/password")


@dataclass
class _Bucket:
    tokens: float
    updated: float


@dataclass
class Limiter:
    """A classic token bucket: `rate` tokens per minute, `burst` capacity."""

    rate_per_minute: int
    burst: int
    _buckets: dict[str, _Bucket] = field(default_factory=dict)
    _last_sweep: float = 0.0

    def check(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        now = now if now is not None else time.monotonic()
        per_second = self.rate_per_minute / 60.0
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _Bucket(tokens=float(self.burst), updated=now)
            self._buckets[key] = bucket
        else:
            bucket.tokens = min(self.burst, bucket.tokens + (now - bucket.updated) * per_second)
            bucket.updated = now

        self._sweep(now)
        if bucket.tokens < 1.0:
            deficit = 1.0 - bucket.tokens
            return False, max(1.0, deficit / per_second if per_second else 60.0)
        bucket.tokens -= 1.0
        return True, 0.0

    def _sweep(self, now: float) -> None:
        """Drop idle buckets so an IP-keyed map cannot grow without bound."""
        if now - self._last_sweep < 60.0:
            return
        self._last_sweep = now
        stale = [key for key, b in self._buckets.items()
                 if b.tokens >= self.burst and now - b.updated > 300.0]
        for key in stale:
            self._buckets.pop(key, None)


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, rate_per_minute: int, burst: int, auth_rate_per_minute: int) -> None:
        super().__init__(app)
        self._general = Limiter(rate_per_minute, burst)
        self._auth = Limiter(auth_rate_per_minute, max(3, auth_rate_per_minute // 2))

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if path in ("/health", "/ready", "/metrics"):
            return await call_next(request)

        if path.startswith(_AUTH_PATHS):
            limiter, key = self._auth, f"auth:{_client_key(request)}"
        else:
            limiter, key = self._general, f"api:{_principal_key(request)}"

        allowed, retry_after = limiter.check(key)
        if not allowed:
            log.warning("rate limited", extra={"route": path, "bucket": key.split(":", 1)[0]})
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(int(retry_after))},
                content={"error": {
                    "code": "rate_limited",
                    "message": "too many requests; slow down",
                    "details": {"retry_after_seconds": int(retry_after)},
                    "correlation_id": current_context().correlation_id,
                }},
            )
        return await call_next(request)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def _principal_key(request: Request) -> str:
    """Key authenticated traffic to the credential, not the IP.

    Middleware runs before dependencies, so the principal is not resolved yet;
    the credential itself is the next best stable key. Only a short digest of
    it is used -- a raw token must never become a dictionary key that could be
    logged or dumped.
    """
    api_key = request.headers.get("X-API-Key")
    if api_key:
        return f"key:{_digest(api_key)}"
    authorization = request.headers.get("Authorization")
    if authorization:
        return f"tok:{_digest(authorization)}"
    return f"ip:{_client_key(request)}"


def _digest(secret: str) -> str:
    import hashlib

    return hashlib.sha256(secret.encode("utf-8", "ignore")).hexdigest()[:24]
