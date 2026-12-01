"""Vendor DTOs.

Bank details never appear in a vendor response. The read model exposes only
the last four digits and a salted fingerprint -- enough for a human to confirm
"yes, that's the account we know" without the response body becoming a payment
credential. Full details require ``vendors:bank_read`` on a separate, audited
endpoint.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import EmailStr, Field

from ledgermind.api.schemas.common import Schema
from ledgermind.domain.vendors.models import BankAccountRef, Vendor, VendorRisk, VendorStatus


class BankRefOut(Schema):
    last4: str
    currency: str
    country: str
    fingerprint: str = Field(description="Salted hash; identifies the account without revealing it.")
    updated_at: datetime

    @classmethod
    def of(cls, bank: BankAccountRef | None) -> "BankRefOut | None":
        if bank is None:
            return None
        return cls(last4=bank.last4, currency=bank.currency, country=bank.country,
                   fingerprint=bank.fingerprint, updated_at=bank.updated_at)


class BankChangeOut(Schema):
    at: datetime
    old_last4: str | None
    new_last4: str
    changed_by: str
    verified: bool
    verified_by: str | None = None


class VendorOut(Schema):
    id: str
    tenant_id: str
    name: str
    normalized_name: str
    status: VendorStatus
    risk: VendorRisk
    email: str | None
    default_currency: str
    default_gl_code: str | None
    payment_terms_days: int
    early_pay_discount_pct: float
    early_pay_discount_days: int
    payable: bool = Field(description="Whether payments to this vendor are currently permitted.")
    recently_changed_bank: bool
    bank: BankRefOut | None
    bank_change_history: list[BankChangeOut]
    created_at: datetime
    updated_at: datetime
    version: int

    @classmethod
    def of(cls, vendor: Vendor) -> "VendorOut":
        return cls(
            id=vendor.id, tenant_id=vendor.tenant_id, name=vendor.name,
            normalized_name=vendor.normalized_name, status=vendor.status, risk=vendor.risk,
            email=vendor.email, default_currency=vendor.default_currency,
            default_gl_code=vendor.default_gl_code, payment_terms_days=vendor.payment_terms_days,
            early_pay_discount_pct=vendor.early_pay_discount_pct,
            early_pay_discount_days=vendor.early_pay_discount_days,
            payable=vendor.payable, recently_changed_bank=vendor.recently_changed_bank,
            bank=BankRefOut.of(vendor.bank),
            bank_change_history=[
                BankChangeOut(at=ev.at, old_last4=ev.old_last4, new_last4=ev.new_last4,
                              changed_by=ev.changed_by, verified=ev.verified,
                              verified_by=ev.verified_by)
                for ev in vendor.bank_change_history
            ],
            created_at=vendor.created_at, updated_at=vendor.updated_at, version=vendor.version,
        )


class CreateVendorRequest(Schema):
    name: str = Field(min_length=2, max_length=160)
    email: EmailStr | None = None
    default_currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    default_gl_code: str | None = Field(default=None, max_length=40)
    payment_terms_days: int = Field(default=30, ge=0, le=365)
    early_pay_discount_pct: float = Field(default=0.0, ge=0, le=50)
    early_pay_discount_days: int = Field(default=0, ge=0, le=180)
    account_number: str | None = Field(default=None, min_length=4, max_length=34)
    routing_number: str | None = Field(default=None, min_length=4, max_length=34)


class UpdateBankRequest(Schema):
    """Changing a vendor's bank account is the single highest-risk write in AP.

    It puts the vendor on hold, is recorded in the change history, and requires
    an independent verification step before any payment can be released.
    """

    account_number: str = Field(min_length=4, max_length=34)
    routing_number: str = Field(min_length=4, max_length=34)


class RevealedBankOut(Schema):
    vendor_id: str
    details: str | None = Field(description="Decrypted bank details. This read is audited.")
