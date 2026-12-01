"""Ambient request / job context propagated via contextvars.

One AP operation (process an invoice) fans out across extraction, matching,
policy, risk and approval steps on several workers. Every log line, audit row
and outbound call carries the same ``correlation_id`` and the acting
``actor_id`` / ``tenant_id``, so a single invoice's journey is reconstructable
and every automated action is attributable.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from typing import Any

from ledgermind.core.ids import new_id


@dataclass(frozen=True, slots=True)
class RequestContext:
    correlation_id: str
    tenant_id: str | None = None
    actor_id: str | None = None
    actor_kind: str = "anonymous"  # user | api_key | agent | worker | system | integration
    actor_label: str = ""
    route: str | None = None
    client_ip: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(cls, **kwargs: Any) -> RequestContext:
        kwargs.setdefault("correlation_id", new_id("corr"))
        return cls(**kwargs)

    def logging_fields(self) -> dict[str, Any]:
        out: dict[str, Any] = {"correlation_id": self.correlation_id, "actor_kind": self.actor_kind}
        if self.actor_id:
            out["actor_id"] = self.actor_id
        if self.tenant_id:
            out["tenant_id"] = self.tenant_id
        if self.route:
            out["route"] = self.route
        out.update(self.extra)
        return out


_CONTEXT: ContextVar[RequestContext | None] = ContextVar("ledgermind_context", default=None)
_SYSTEM = RequestContext(correlation_id="corr_system", actor_kind="system", actor_id="system")


def current_context() -> RequestContext:
    return _CONTEXT.get() or _SYSTEM


def set_context(ctx: RequestContext) -> Token:
    return _CONTEXT.set(ctx)


def reset_context(token: Token) -> None:
    _CONTEXT.reset(token)


@contextlib.contextmanager
def bind_context(**overrides: Any) -> Iterator[RequestContext]:
    base = _CONTEXT.get()
    if base is None:
        ctx = RequestContext.new(**overrides)
    else:
        extra = overrides.pop("extra", None)
        ctx = replace(base, **overrides)
        if extra:
            ctx = replace(ctx, extra={**base.extra, **extra})
    token = _CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _CONTEXT.reset(token)


@contextlib.contextmanager
def worker_context(correlation_id: str, tenant_id: str | None = None, *, actor_kind: str = "worker") -> Iterator[RequestContext]:
    ctx = RequestContext(correlation_id=correlation_id, tenant_id=tenant_id, actor_kind=actor_kind, actor_id=actor_kind)
    token = _CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _CONTEXT.reset(token)
