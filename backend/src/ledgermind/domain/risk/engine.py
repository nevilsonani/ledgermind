"""Duplicate and anomaly / fraud detection.

This is the control layer that protects actual money. It runs cheap, explainable
checks before any payment:

* **Duplicate detection** -- the most common AP error. Same vendor + same
  invoice number is an exact duplicate; same vendor + same amount + near date is
  a fuzzy duplicate (re-sent invoice, double entry). Both split cash and cause
  double payment.
* **Fraud signals** -- a vendor whose bank details just changed (the classic
  "please update our payment details" scam), a brand-new vendor being paid a
  large amount, a round-number invoice just under an approval threshold
  (threshold gaming), weekend/after-hours submission, or an unusually large
  amount versus the vendor's history.

Every signal carries a severity and a human-readable reason; nothing here is a
black box. Blocking signals stop straight-through processing and force review.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum

from ledgermind.core.money import Money


class RiskSeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def blocks_straight_through(self) -> bool:
        return self in {RiskSeverity.MEDIUM, RiskSeverity.HIGH, RiskSeverity.CRITICAL}


class RiskCode(StrEnum):
    EXACT_DUPLICATE = "exact_duplicate"
    FUZZY_DUPLICATE = "fuzzy_duplicate"
    VENDOR_BANK_CHANGED = "vendor_bank_changed"
    NEW_VENDOR_LARGE_PAYMENT = "new_vendor_large_payment"
    THRESHOLD_GAMING = "threshold_gaming"
    AMOUNT_ANOMALY = "amount_anomaly"
    DUPLICATE_PO_BILLING = "duplicate_po_billing"
    WEEKEND_SUBMISSION = "weekend_submission"
    UNUSUAL_VENDOR_INACTIVE = "inactive_vendor"


@dataclass(frozen=True, slots=True)
class RiskSignal:
    code: RiskCode
    severity: RiskSeverity
    reason: str
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"code": self.code.value, "severity": self.severity.value, "reason": self.reason, "evidence": self.evidence}


@dataclass(frozen=True, slots=True)
class PriorInvoice:
    """Lightweight projection of an existing invoice for dedup/anomaly checks."""

    id: str
    invoice_number: str
    vendor_id: str | None
    amount_minor: int
    currency: str
    invoice_date: date | None
    po_number: str | None
    status: str


@dataclass(frozen=True, slots=True)
class VendorHistory:
    is_new: bool
    is_active: bool
    bank_recently_changed: bool
    paid_count: int
    mean_amount_minor: int
    max_amount_minor: int


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    signals: tuple[RiskSignal, ...]

    @property
    def has_blocking(self) -> bool:
        return any(s.severity.blocks_straight_through for s in self.signals)

    @property
    def max_severity(self) -> RiskSeverity:
        order = [RiskSeverity.INFO, RiskSeverity.LOW, RiskSeverity.MEDIUM, RiskSeverity.HIGH, RiskSeverity.CRITICAL]
        return max((s.severity for s in self.signals), key=order.index, default=RiskSeverity.INFO)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(s.code.value for s in self.signals)


# Thresholds used by the anomaly checks. Configuration-friendly defaults.
_NEW_VENDOR_LARGE_MINOR = 1_000_00          # $1,000.00
_THRESHOLD_GAMING_BAND = 0.03               # within 3% under a round threshold
_COMMON_THRESHOLDS_MINOR = (1_000_00, 5_000_00, 10_000_00, 25_000_00, 50_000_00)
_ANOMALY_MULTIPLE = 3.0                     # amount > 3x the vendor's historical max


def assess_risk(
    *,
    amount: Money,
    invoice_number: str,
    vendor_id: str | None,
    po_number: str | None,
    invoice_date: date | None,
    submitted_weekday: int | None,       # 0=Mon .. 6=Sun
    priors: list[PriorInvoice],
    vendor_history: VendorHistory | None,
    duplicate_window_days: int = 120,
) -> RiskAssessment:
    """Run all checks and return the signals. Pure function."""
    signals: list[RiskSignal] = []
    amt = amount.minor

    # -- duplicates ------------------------------------------------------- #
    inv_norm = _norm(invoice_number)
    for prior in priors:
        if prior.status in ("void", "rejected"):
            continue
        same_vendor = vendor_id is not None and prior.vendor_id == vendor_id
        if inv_norm and _norm(prior.invoice_number) == inv_norm and same_vendor:
            signals.append(RiskSignal(
                RiskCode.EXACT_DUPLICATE, RiskSeverity.CRITICAL,
                f"Invoice number {invoice_number} already exists for this vendor (invoice {prior.id}).",
                {"duplicate_of": prior.id},
            ))
            break
    else:
        # fuzzy: same vendor + same amount + close date, different/again number
        for prior in priors:
            if prior.status in ("void", "rejected"):
                continue
            if vendor_id and prior.vendor_id == vendor_id and prior.amount_minor == amt and prior.currency == amount.currency:
                if _within_days(invoice_date, prior.invoice_date, duplicate_window_days):
                    signals.append(RiskSignal(
                        RiskCode.FUZZY_DUPLICATE, RiskSeverity.HIGH,
                        f"Same vendor and amount ({amount}) as invoice {prior.id} within {duplicate_window_days} days.",
                        {"possible_duplicate_of": prior.id},
                    ))
                    break

    # same PO billed twice
    if po_number:
        po_hits = [p for p in priors if p.po_number == po_number and p.status not in ("void", "rejected")]
        if po_hits:
            signals.append(RiskSignal(
                RiskCode.DUPLICATE_PO_BILLING, RiskSeverity.MEDIUM,
                f"Purchase order {po_number} has already been billed ({len(po_hits)} prior invoice(s)).",
                {"prior_count": len(po_hits)},
            ))

    # -- vendor / fraud signals ------------------------------------------ #
    if vendor_history is not None:
        if vendor_history.bank_recently_changed:
            signals.append(RiskSignal(
                RiskCode.VENDOR_BANK_CHANGED, RiskSeverity.CRITICAL,
                "Vendor bank details changed recently and are not re-verified; high fraud risk.",
            ))
        if not vendor_history.is_active:
            signals.append(RiskSignal(
                RiskCode.UNUSUAL_VENDOR_INACTIVE, RiskSeverity.HIGH,
                "Vendor is not in an active/payable state.",
            ))
        if vendor_history.is_new and amt >= _NEW_VENDOR_LARGE_MINOR:
            signals.append(RiskSignal(
                RiskCode.NEW_VENDOR_LARGE_PAYMENT, RiskSeverity.HIGH,
                f"Large payment ({amount}) to a brand-new vendor with no payment history.",
            ))
        if vendor_history.paid_count >= 3 and vendor_history.max_amount_minor > 0:
            if amt > vendor_history.max_amount_minor * _ANOMALY_MULTIPLE:
                signals.append(RiskSignal(
                    RiskCode.AMOUNT_ANOMALY, RiskSeverity.MEDIUM,
                    f"Amount {amount} is more than {_ANOMALY_MULTIPLE:g}x this vendor's historical maximum.",
                    {"historical_max_minor": vendor_history.max_amount_minor},
                ))

    # -- threshold gaming ------------------------------------------------- #
    for threshold in _COMMON_THRESHOLDS_MINOR:
        if amount.currency == "USD" and threshold * (1 - _THRESHOLD_GAMING_BAND) <= amt < threshold:
            signals.append(RiskSignal(
                RiskCode.THRESHOLD_GAMING, RiskSeverity.LOW,
                f"Amount {amount} sits just under the ${threshold // 100:,} approval threshold.",
                {"threshold_minor": threshold},
            ))
            break

    # -- timing ----------------------------------------------------------- #
    if submitted_weekday in (5, 6):
        signals.append(RiskSignal(
            RiskCode.WEEKEND_SUBMISSION, RiskSeverity.INFO,
            "Invoice submitted over the weekend.",
        ))

    return RiskAssessment(tuple(signals))


def _norm(value: str) -> str:
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


def _within_days(a: date | None, b: date | None, days: int) -> bool:
    if a is None or b is None:
        return True  # unknown dates: be conservative, treat as within window
    return abs((a - b).days) <= days
