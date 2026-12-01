"""The three-way match engine.

Compares an invoice against its purchase order and goods receipt and produces a
structured, explainable result: which lines matched, which raised exceptions,
and why. Pure and deterministic -- no IO -- so it is tested exhaustively against
hand-built scenarios (overbilling, price creep, short receipt, quantity over-
run, no-PO) in microseconds.

Tolerances are configuration, not magic numbers: a 2% price tolerance absorbs
rounding and FX noise, while a hard quantity rule catches you being billed for
more than you ordered.
"""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from ledgermind.core.money import Money
from ledgermind.domain.invoices.models import Invoice
from ledgermind.domain.procurement.models import GoodsReceipt, PurchaseOrder


class MatchType(StrEnum):
    THREE_WAY = "three_way"   # invoice <-> PO <-> receipt
    TWO_WAY = "two_way"       # invoice <-> PO (services / no receipt)
    NONE = "none"             # no PO at all (non-PO invoice)


class MatchStatus(StrEnum):
    MATCHED = "matched"
    EXCEPTION = "exception"
    NOT_APPLICABLE = "not_applicable"


class ExceptionCode(StrEnum):
    NO_PO = "no_po"
    PO_VENDOR_MISMATCH = "po_vendor_mismatch"
    CURRENCY_MISMATCH = "currency_mismatch"
    PRICE_OVER_TOLERANCE = "price_over_tolerance"
    QUANTITY_OVER_ORDERED = "quantity_over_ordered"
    QUANTITY_OVER_RECEIVED = "quantity_over_received"
    NOT_RECEIVED = "not_received"
    LINE_NOT_ON_PO = "line_not_on_po"
    TOTAL_OVER_PO = "total_over_po"
    AMOUNT_OVER_TOLERANCE = "amount_over_tolerance"


@dataclass(frozen=True, slots=True)
class MatchTolerance:
    price_pct: Decimal = Decimal("2.0")
    quantity_pct: Decimal = Decimal("0.0")
    amount_abs: Money = field(default_factory=lambda: Money.from_major("1.00"))

    @classmethod
    def from_settings(cls, *, price_pct: float, quantity_pct: float, amount_major: float, currency: str) -> MatchTolerance:
        return cls(price_pct=Decimal(str(price_pct)), quantity_pct=Decimal(str(quantity_pct)),
                   amount_abs=Money.from_major(str(amount_major), currency))


@dataclass(frozen=True, slots=True)
class LineMatch:
    invoice_line_no: int
    po_line_no: int | None
    status: MatchStatus
    exceptions: tuple[ExceptionCode, ...] = ()
    detail: str = ""


@dataclass(frozen=True, slots=True)
class MatchResult:
    match_type: MatchType
    status: MatchStatus
    exceptions: tuple[ExceptionCode, ...]
    line_matches: tuple[LineMatch, ...]
    explanation: str
    po_id: str | None = None
    receipt_id: str | None = None

    @property
    def is_clean(self) -> bool:
        return self.status is MatchStatus.MATCHED

    def to_summary(self) -> dict:
        return {
            "match_type": self.match_type.value,
            "status": self.status.value,
            "exceptions": [e.value for e in self.exceptions],
            "explanation": self.explanation,
            "po_id": self.po_id,
            "receipt_id": self.receipt_id,
            "lines": [
                {"invoice_line": lm.invoice_line_no, "po_line": lm.po_line_no,
                 "status": lm.status.value, "exceptions": [e.value for e in lm.exceptions], "detail": lm.detail}
                for lm in self.line_matches
            ],
        }


def match_invoice(
    invoice: Invoice,
    po: PurchaseOrder | None,
    receipt: GoodsReceipt | None,
    *,
    tolerance: MatchTolerance,
) -> MatchResult:
    """Run the appropriate match for an invoice. Pure function."""
    if po is None:
        return MatchResult(
            match_type=MatchType.NONE, status=MatchStatus.NOT_APPLICABLE,
            exceptions=(ExceptionCode.NO_PO,), line_matches=(),
            explanation="No purchase order referenced; non-PO invoice requires policy-based approval.",
        )

    exceptions: list[ExceptionCode] = []
    line_matches: list[LineMatch] = []

    # Header checks.
    if invoice.vendor_id and po.vendor_id and invoice.vendor_id != po.vendor_id:
        exceptions.append(ExceptionCode.PO_VENDOR_MISMATCH)
    if invoice.currency != po.currency:
        exceptions.append(ExceptionCode.CURRENCY_MISMATCH)
        return MatchResult(
            match_type=MatchType.THREE_WAY if po.requires_receipt else MatchType.TWO_WAY,
            status=MatchStatus.EXCEPTION, exceptions=tuple(exceptions), line_matches=(),
            explanation=f"Invoice currency {invoice.currency} does not match PO currency {po.currency}.",
            po_id=po.id,
        )

    three_way = po.requires_receipt and receipt is not None
    match_type = MatchType.THREE_WAY if po.requires_receipt else MatchType.TWO_WAY
    if po.requires_receipt and receipt is None:
        exceptions.append(ExceptionCode.NOT_RECEIVED)

    # Line-by-line.
    for inv_line in invoice.lines:
        po_line = po.line_by_no(inv_line.po_line_no) if inv_line.po_line_no else _guess_po_line(po, inv_line)
        if po_line is None:
            line_matches.append(LineMatch(inv_line.line_no, None, MatchStatus.EXCEPTION,
                                          (ExceptionCode.LINE_NOT_ON_PO,), "Invoice line has no matching PO line."))
            exceptions.append(ExceptionCode.LINE_NOT_ON_PO)
            continue

        line_exc: list[ExceptionCode] = []
        details: list[str] = []

        # Price tolerance -- one-sided, like the header TOTAL_OVER_PO check.
        # Being *under*charged is not a control failure: a vendor honouring a
        # discount must not land in the exception queue, or the touchless rate
        # dies of false positives and real exceptions get lost in the noise.
        overcharged = inv_line.unit_price > po_line.unit_price
        if overcharged and not inv_line.unit_price.within(po_line.unit_price, pct_tol=tolerance.price_pct):
            line_exc.append(ExceptionCode.PRICE_OVER_TOLERANCE)
            details.append(f"unit price {inv_line.unit_price} vs PO {po_line.unit_price} (> {tolerance.price_pct}%)")

        # Quantity vs ordered (allow configured over-run %).
        max_qty = po_line.quantity * (1 + float(tolerance.quantity_pct) / 100)
        already = po_line.billed_quantity
        if inv_line.quantity + already > max_qty + 1e-9:
            line_exc.append(ExceptionCode.QUANTITY_OVER_ORDERED)
            details.append(f"billing {inv_line.quantity} + prior {already} exceeds ordered {po_line.quantity}")

        # Quantity vs received (three-way only).
        if three_way:
            received = receipt.received_quantity(po_line.line_no) if receipt else 0.0
            if inv_line.quantity > received + 1e-9:
                line_exc.append(ExceptionCode.QUANTITY_OVER_RECEIVED)
                details.append(f"billing {inv_line.quantity} but only {received} received")

        # Line amount tolerance -- also one-sided, for the same reason. This
        # catches arithmetic that does not follow from the line's own price and
        # quantity (e.g. a quietly added "handling" uplift).
        expected_amount = po_line.unit_price * inv_line.quantity
        if (inv_line.amount > expected_amount
                and not inv_line.amount.within(expected_amount, abs_tol=tolerance.amount_abs,
                                               pct_tol=tolerance.price_pct)):
            line_exc.append(ExceptionCode.AMOUNT_OVER_TOLERANCE)
            details.append(f"amount {inv_line.amount} vs expected {expected_amount}")

        status = MatchStatus.EXCEPTION if line_exc else MatchStatus.MATCHED
        line_matches.append(LineMatch(inv_line.line_no, po_line.line_no, status, tuple(line_exc), "; ".join(details)))
        exceptions.extend(line_exc)

    # Total vs PO.
    if invoice.total is not None and invoice.total.currency == po.currency:
        if invoice.total.minor > po.total.minor and not invoice.total.within(po.total, abs_tol=tolerance.amount_abs, pct_tol=tolerance.price_pct):
            exceptions.append(ExceptionCode.TOTAL_OVER_PO)

    exceptions = list(dict.fromkeys(exceptions))  # dedup, keep order
    status = MatchStatus.MATCHED if not exceptions else MatchStatus.EXCEPTION
    explanation = _explain(match_type, status, exceptions)
    return MatchResult(
        match_type=match_type, status=status, exceptions=tuple(exceptions),
        line_matches=tuple(line_matches), explanation=explanation,
        po_id=po.id, receipt_id=receipt.id if receipt else None,
    )


def _guess_po_line(po: PurchaseOrder, inv_line) -> object | None:
    """Best-effort line association when the invoice omits a PO line number.

    Prefers an exact SKU match, else a unique description token overlap. Returns
    None rather than guessing wildly -- a wrong association hides a real
    exception, so we'd rather flag "line not on PO" and let a human look.
    """
    if inv_line.sku:
        hits = [line for line in po.lines if line.sku and line.sku == inv_line.sku]
        if len(hits) == 1:
            return hits[0]
    inv_tokens = _tokens(inv_line.description)
    if not inv_tokens:
        return None

    scored = []
    for line in po.lines:
        po_tokens = _tokens(line.description)
        overlap = len(inv_tokens & po_tokens)
        if not overlap:
            continue
        # One shared *generic* word is not evidence. "Executive massage chair"
        # and "Ergonomic chair" overlap on "chair", and associating them would
        # report a price exception on an item nobody ordered -- sending the
        # approver to argue about price instead of about the item. A single
        # token only counts when it is the whole of one description.
        if overlap == 1 and min(len(inv_tokens), len(po_tokens)) > 1:
            continue
        scored.append((overlap, line))

    if not scored:
        return None
    scored.sort(key=lambda s: s[0], reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


# Words that carry no identifying information, so they cannot count towards
# associating an invoice line with a purchase-order line.
_NOISE = frozenset({"the", "a", "an", "and", "or", "of", "for", "with", "per",
                    "unit", "units", "item", "items", "ea", "each", "pack",
                    "service", "services", "charge", "charges", "fee", "fees"})


def _tokens(description: str) -> set[str]:
    return {
        token for token in re.split(r"[^a-z0-9]+", description.lower())
        if token and token not in _NOISE and len(token) > 1
    }


def _explain(match_type: MatchType, status: MatchStatus, exceptions: list[ExceptionCode]) -> str:
    if status is MatchStatus.MATCHED:
        return f"{match_type.value.replace('_', '-')} match clean: invoice agrees with the purchase order" \
               + (" and goods receipt" if match_type is MatchType.THREE_WAY else "") + "."
    friendly = {
        ExceptionCode.PRICE_OVER_TOLERANCE: "billed price exceeds the agreed PO price",
        ExceptionCode.QUANTITY_OVER_ORDERED: "billed quantity exceeds what was ordered",
        ExceptionCode.QUANTITY_OVER_RECEIVED: "billed quantity exceeds what was received",
        ExceptionCode.NOT_RECEIVED: "no goods receipt recorded yet",
        ExceptionCode.LINE_NOT_ON_PO: "an invoice line is not on the PO",
        ExceptionCode.TOTAL_OVER_PO: "invoice total exceeds the PO total",
        ExceptionCode.PO_VENDOR_MISMATCH: "invoice vendor differs from the PO vendor",
        ExceptionCode.CURRENCY_MISMATCH: "currency mismatch",
        ExceptionCode.AMOUNT_OVER_TOLERANCE: "a line amount is outside tolerance",
    }
    reasons = "; ".join(friendly.get(e, e.value) for e in exceptions)
    return f"Match exception: {reasons}."
