"""Shared response primitives.

Two conventions hold across every endpoint:

* **Money is never a float.** It crosses the wire as integer minor units plus
  a currency, with a pre-formatted ``display`` string for the UI. A JSON float
  cannot represent 1234.56 exactly, and an AP system that rounds is a liability.
* **Errors share one envelope.** ``{"error": {"code", "message", "details",
  "correlation_id"}}`` -- the code is stable and machine-branchable, the
  correlation id ties the response to the server logs.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from ledgermind.core.money import Money

T = TypeVar("T")


class Schema(BaseModel):
    """Base for every DTO: reject unknown fields on input, so a typo in a
    client payload fails loudly instead of being silently ignored."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class MoneyOut(Schema):
    minor: int = Field(description="Amount in the currency's smallest unit (cents for USD).")
    currency: str
    major: Decimal = Field(description="Decimal major-unit value; exact, never a float.")
    display: str

    @classmethod
    def of(cls, amount: Money | None) -> "MoneyOut | None":
        if amount is None:
            return None
        return cls(minor=amount.minor, currency=amount.currency,
                   major=amount.major, display=str(amount))


class ErrorBody(Schema):
    code: str = Field(examples=["policy_violation"])
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None


class ErrorEnvelope(Schema):
    error: ErrorBody


class Page(Schema, Generic[T]):
    items: list[T]
    count: int = Field(description="Number of items in this page.")
    limit: int
    offset: int
    has_more: bool

    @classmethod
    def of(cls, items: list[T], *, limit: int, offset: int) -> "Page[T]":
        # has_more is derived from a full page rather than a COUNT(*): on the
        # hot list endpoints an extra aggregate per request is not worth the
        # precision, and the UI only needs to know whether to show "next".
        return cls(items=items, count=len(items), limit=limit, offset=offset,
                   has_more=len(items) >= limit)


class Acknowledged(Schema):
    ok: bool = True
    message: str = ""
