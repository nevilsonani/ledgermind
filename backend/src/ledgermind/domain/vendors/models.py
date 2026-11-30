"""Vendor master and bank details.

The vendor's bank account is the single most fraud-sensitive field in the whole
system: the most common AP fraud is a "bank detail change" email that reroutes a
legitimate vendor's payments to an attacker. So this domain:

* treats a change of bank details as a **first-class, audited event** that the
  risk engine can flag and that can require re-verification before any payment;
* never stores the account number in the clear on the aggregate -- only a
  non-secret ``last4`` and a fingerprint for change-detection live here; the
  ciphertext lives in the repository layer.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from ledgermind.core.errors import ValidationError

_SLUG = re.compile(r"[^a-z0-9]+")


class VendorStatus(StrEnum):
    PENDING = "pending"        # created, not yet verified for payment
    ACTIVE = "active"
    ON_HOLD = "on_hold"        # payments blocked (e.g. after a bank change)
    BLOCKED = "blocked"        # compliance / sanctions
    ARCHIVED = "archived"


class VendorRisk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True, slots=True)
class BankAccountRef:
    """Non-secret descriptor of a bank account.

    ``fingerprint`` is a salted hash of the full account+routing, used only to
    detect *changes* ("did the bank details differ from last time?") without
    holding the secret here. The secret ciphertext is in the repo.
    """

    last4: str
    fingerprint: str
    currency: str = "USD"
    country: str = "US"
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @staticmethod
    def fingerprint_of(account_number: str, routing: str, *, salt: str = "ledgermind-bank") -> str:
        norm = re.sub(r"\s+", "", f"{routing}:{account_number}").upper()
        return hashlib.sha256(f"{salt}:{norm}".encode()).hexdigest()

    @classmethod
    def build(cls, account_number: str, routing: str, *, currency: str = "USD", country: str = "US") -> BankAccountRef:
        digits = re.sub(r"\D", "", account_number)
        if len(digits) < 4:
            raise ValidationError("bank account number looks invalid")
        return cls(last4=digits[-4:], fingerprint=cls.fingerprint_of(account_number, routing),
                   currency=currency, country=country)

    def differs_from(self, other: BankAccountRef | None) -> bool:
        return other is None or self.fingerprint != other.fingerprint


@dataclass(slots=True)
class BankChangeEvent:
    at: datetime
    old_last4: str | None
    new_last4: str
    changed_by: str
    verified: bool = False
    verified_by: str | None = None


@dataclass(slots=True)
class Vendor:
    id: str
    tenant_id: str
    name: str
    normalized_name: str = ""
    status: VendorStatus = VendorStatus.PENDING
    risk: VendorRisk = VendorRisk.LOW
    tax_id_last4: str | None = None
    default_currency: str = "USD"
    default_gl_code: str | None = None
    payment_terms_days: int = 30
    early_pay_discount_pct: float = 0.0
    early_pay_discount_days: int = 0
    bank: BankAccountRef | None = None
    bank_change_history: list[BankChangeEvent] = field(default_factory=list)
    email: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = 1

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValidationError("vendor name is required")
        if not self.normalized_name:
            self.normalized_name = normalize_vendor_name(self.name)
        if not 0 <= self.early_pay_discount_pct <= 100:
            raise ValidationError("early_pay_discount_pct out of range")

    @property
    def payable(self) -> bool:
        return self.status is VendorStatus.ACTIVE

    def set_bank(self, new_bank: BankAccountRef, *, changed_by: str, now: datetime) -> bool:
        """Record new bank details. Returns True if they *changed* (a risk event).

        A change moves the vendor ON_HOLD until re-verified -- payments are
        blocked in the meantime, which is the control that defeats bank-change
        fraud. The first time details are set (pending vendor onboarding) is not
        treated as a suspicious change.
        """
        changed = new_bank.differs_from(self.bank)
        is_first = self.bank is None
        if changed and not is_first:
            self.bank_change_history.append(BankChangeEvent(
                at=now, old_last4=self.bank.last4 if self.bank else None,
                new_last4=new_bank.last4, changed_by=changed_by,
            ))
            self.status = VendorStatus.ON_HOLD
        self.bank = new_bank
        self.touch(now)
        return changed and not is_first

    def verify_bank(self, *, verified_by: str, now: datetime) -> None:
        if self.bank_change_history:
            last = self.bank_change_history[-1]
            last.verified = True
            last.verified_by = verified_by
        if self.status is VendorStatus.ON_HOLD:
            self.status = VendorStatus.ACTIVE
        self.touch(now)

    def activate(self, now: datetime) -> None:
        if self.status is VendorStatus.PENDING and self.bank is not None:
            self.status = VendorStatus.ACTIVE
            self.touch(now)

    def block(self, now: datetime) -> None:
        self.status = VendorStatus.BLOCKED
        self.touch(now)

    @property
    def recently_changed_bank(self) -> bool:
        return any(not e.verified for e in self.bank_change_history)

    def touch(self, now: datetime) -> None:
        self.updated_at = now
        self.version += 1


def normalize_vendor_name(name: str) -> str:
    """Canonical form for fuzzy vendor matching / dedup.

    Strips legal suffixes and punctuation so "Acme, Inc." and "ACME Incorporated"
    collapse to the same key -- important because duplicate-vendor records split
    spend and hide duplicate invoices.
    """
    lowered = name.lower().strip()
    lowered = re.sub(r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|gmbh|plc|sa|ag|pvt)\b", "", lowered)
    lowered = _SLUG.sub(" ", lowered)
    return " ".join(lowered.split())
