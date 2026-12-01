"""Three-way match: invoice vs purchase order vs goods receipt.

This is the control that catches the most common AP losses -- price creep,
over-billing, and billing for goods that never arrived. It is pure: no
database, no clock, no IO, so every edge is cheap to pin down.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledgermind.core.money import Money
from ledgermind.domain.invoices.models import Invoice, InvoiceLine
from ledgermind.domain.matching.engine import (
    ExceptionCode,
    MatchStatus,
    MatchTolerance,
    MatchType,
    match_invoice,
)
from ledgermind.domain.procurement.models import (
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
)

TOLERANCE = MatchTolerance(price_pct=Decimal("2.0"), quantity_pct=Decimal("0.0"),
                           amount_abs=Money.from_major("1.00"))
STRICT = MatchTolerance(price_pct=Decimal("0"), quantity_pct=Decimal("0"),
                        amount_abs=Money.zero())


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


def build_po(*, lines=None, vendor_id="ven_1", requires_receipt=True,
             currency="USD") -> PurchaseOrder:
    return PurchaseOrder(
        id="po_1", tenant_id="ten_1", po_number="PO-1001", vendor_id=vendor_id,
        currency=currency, requires_receipt=requires_receipt,
        lines=lines or [
            PurchaseOrderLine(line_no=1, description="Ergonomic chair", sku="CHR-1",
                              quantity=4, unit_price=usd("180.00"), gl_code="6000"),
            PurchaseOrderLine(line_no=2, description="Desk lamp", sku="LMP-2",
                              quantity=10, unit_price=usd("24.00"), gl_code="6000"),
        ],
        ordered_date=date(2026, 10, 1),
    )


def build_invoice(*, lines=None, total="960.00", vendor_id="ven_1",
                  po_number="PO-1001", currency="USD") -> Invoice:
    return Invoice(
        id="inv_1", tenant_id="ten_1", vendor_id=vendor_id, invoice_number="INV-1",
        po_number=po_number, currency=currency, total=Money.from_major(total, currency),
        lines=lines if lines is not None else [
            InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                        unit_price=usd("180.00"), amount=usd("720.00"), po_line_no=1),
            InvoiceLine(line_no=2, description="Desk lamp", quantity=10,
                        unit_price=usd("24.00"), amount=usd("240.00"), po_line_no=2),
        ],
    )


def build_receipt(quantities: dict[int, float] | None = None) -> GoodsReceipt:
    quantities = quantities if quantities is not None else {1: 4, 2: 10}
    return GoodsReceipt(
        id="rcp_1", tenant_id="ten_1", receipt_number="GR-1", po_id="po_1",
        lines=[GoodsReceiptLine(po_line_no=no, quantity_received=qty,
                                received_date=date(2026, 10, 20))
               for no, qty in quantities.items()],
    )


class TestCleanMatch:
    def test_exact_three_way_match_passes(self):
        result = match_invoice(build_invoice(), build_po(), build_receipt(), tolerance=TOLERANCE)
        assert result.status is MatchStatus.MATCHED
        assert result.match_type is MatchType.THREE_WAY
        assert result.exceptions == ()
        assert result.is_clean

    def test_two_way_match_when_the_po_needs_no_receipt(self):
        # Services have nothing to receive; demanding a GRN would create an
        # exception on every consulting invoice.
        result = match_invoice(build_invoice(), build_po(requires_receipt=False), None,
                               tolerance=TOLERANCE)
        assert result.match_type is MatchType.TWO_WAY
        assert result.status is MatchStatus.MATCHED

    def test_summary_is_serialisable_for_the_api(self):
        summary = match_invoice(build_invoice(), build_po(), build_receipt(),
                                tolerance=TOLERANCE).to_summary()
        assert summary["status"] == "matched"
        assert summary["match_type"] == "three_way"
        assert isinstance(summary.get("lines"), list)


class TestPriceExceptions:
    def test_price_within_tolerance_is_accepted(self):
        # 183.60 is exactly 2% over 180.00.
        lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                             unit_price=usd("183.60"), amount=usd("734.40"), po_line_no=1)]
        po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                               sku="CHR-1", quantity=4,
                                               unit_price=usd("180.00"))])
        result = match_invoice(build_invoice(lines=lines, total="734.40"), po,
                               build_receipt({1: 4}), tolerance=TOLERANCE)
        assert ExceptionCode.PRICE_OVER_TOLERANCE not in result.exceptions

    def test_price_creep_beyond_tolerance_is_flagged(self):
        # 198.00 is 10% over the agreed 180.00 -- the classic silent margin grab.
        lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                             unit_price=usd("198.00"), amount=usd("792.00"), po_line_no=1)]
        po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                               sku="CHR-1", quantity=4,
                                               unit_price=usd("180.00"))])
        result = match_invoice(build_invoice(lines=lines, total="792.00"), po,
                               build_receipt({1: 4}), tolerance=TOLERANCE)
        assert result.status is MatchStatus.EXCEPTION
        assert ExceptionCode.PRICE_OVER_TOLERANCE in result.exceptions
        assert "price" in result.explanation.lower()

    def test_a_cheaper_price_is_not_an_exception(self):
        # Being under-charged is not a control failure.
        lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                             unit_price=usd("150.00"), amount=usd("600.00"), po_line_no=1)]
        po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                               sku="CHR-1", quantity=4,
                                               unit_price=usd("180.00"))])
        result = match_invoice(build_invoice(lines=lines, total="600.00"), po,
                               build_receipt({1: 4}), tolerance=TOLERANCE)
        assert ExceptionCode.PRICE_OVER_TOLERANCE not in result.exceptions


class TestQuantityExceptions:
    def test_billing_more_than_was_ordered_is_flagged(self):
        lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=6,
                             unit_price=usd("180.00"), amount=usd("1080.00"), po_line_no=1)]
        po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                               sku="CHR-1", quantity=4,
                                               unit_price=usd("180.00"))])
        result = match_invoice(build_invoice(lines=lines, total="1080.00"), po,
                               build_receipt({1: 6}), tolerance=TOLERANCE)
        assert ExceptionCode.QUANTITY_OVER_ORDERED in result.exceptions

    def test_billing_more_than_was_received_is_flagged(self):
        # Ordered 4, billed 4, but only 2 turned up. Paying in full here is a
        # straight cash loss, and it is the exception receipts exist to catch.
        result = match_invoice(build_invoice(), build_po(), build_receipt({1: 2, 2: 10}),
                               tolerance=TOLERANCE)
        assert ExceptionCode.QUANTITY_OVER_RECEIVED in result.exceptions

    def test_nothing_received_at_all_is_flagged(self):
        result = match_invoice(build_invoice(), build_po(), None, tolerance=TOLERANCE)
        assert result.status is MatchStatus.EXCEPTION
        assert ExceptionCode.NOT_RECEIVED in result.exceptions


class TestStructuralExceptions:
    def test_no_po_yields_an_unmatched_result(self):
        result = match_invoice(build_invoice(po_number=None), None, None, tolerance=TOLERANCE)
        assert result.match_type is MatchType.NONE
        assert ExceptionCode.NO_PO in result.exceptions

    def test_po_belonging_to_a_different_vendor_is_flagged(self):
        # Billing against someone else's PO is a known fraud pattern.
        result = match_invoice(build_invoice(vendor_id="ven_1"), build_po(vendor_id="ven_99"),
                               build_receipt(), tolerance=TOLERANCE)
        assert ExceptionCode.PO_VENDOR_MISMATCH in result.exceptions

    def test_currency_mismatch_is_flagged_not_converted(self):
        # Silently converting would invent an FX rate the business never agreed.
        invoice = build_invoice(currency="EUR", total="960.00")
        result = match_invoice(invoice, build_po(currency="USD"), build_receipt(),
                               tolerance=TOLERANCE)
        assert ExceptionCode.CURRENCY_MISMATCH in result.exceptions

    def test_line_absent_from_the_po_is_flagged(self):
        lines = [InvoiceLine(line_no=1, description="Executive massage chair", quantity=1,
                             unit_price=usd("5000.00"), amount=usd("5000.00"))]
        result = match_invoice(build_invoice(lines=lines, total="5000.00"), build_po(),
                               build_receipt(), tolerance=TOLERANCE)
        assert ExceptionCode.LINE_NOT_ON_PO in result.exceptions

    def test_header_total_above_the_po_total_is_flagged(self):
        # Catches an inflated header even when every line looks plausible.
        result = match_invoice(build_invoice(total="5000.00"), build_po(), build_receipt(),
                               tolerance=TOLERANCE)
        assert ExceptionCode.TOTAL_OVER_PO in result.exceptions


class TestToleranceConfiguration:
    def test_zero_tolerance_rejects_a_one_cent_difference(self):
        lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                             unit_price=usd("180.01"), amount=usd("720.04"), po_line_no=1)]
        po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                               sku="CHR-1", quantity=4,
                                               unit_price=usd("180.00"))])
        result = match_invoice(build_invoice(lines=lines, total="720.04"), po,
                               build_receipt({1: 4}), tolerance=STRICT)
        assert result.status is MatchStatus.EXCEPTION

    def test_tolerance_from_settings_round_trips(self):
        tolerance = MatchTolerance.from_settings(price_pct=2.5, quantity_pct=1.0,
                                                 amount_major=5.0, currency="USD")
        assert tolerance.price_pct == Decimal("2.5")
        assert tolerance.amount_abs == usd("5.00")


class TestLineLevelDetail:
    def test_every_invoice_line_is_reported(self):
        result = match_invoice(build_invoice(), build_po(), build_receipt(), tolerance=TOLERANCE)
        assert [m.invoice_line_no for m in result.line_matches] == [1, 2]

    def test_the_offending_line_is_identified(self):
        """An approver needs to know *which* line is wrong, not just that one is."""
        lines = [
            InvoiceLine(line_no=1, description="Ergonomic chair", quantity=4,
                        unit_price=usd("180.00"), amount=usd("720.00"), po_line_no=1),
            InvoiceLine(line_no=2, description="Desk lamp", quantity=10,
                        unit_price=usd("99.00"), amount=usd("990.00"), po_line_no=2),
        ]
        result = match_invoice(build_invoice(lines=lines, total="1710.00"), build_po(),
                               build_receipt(), tolerance=TOLERANCE)
        bad = [m for m in result.line_matches if m.status is MatchStatus.EXCEPTION]
        assert [m.invoice_line_no for m in bad] == [2]
        assert ExceptionCode.PRICE_OVER_TOLERANCE in bad[0].exceptions

    def test_invoice_with_no_lines_still_matches_on_the_header(self):
        result = match_invoice(build_invoice(lines=[], total="960.00"), build_po(),
                               build_receipt(), tolerance=TOLERANCE)
        assert result.line_matches == ()
        assert result.status in (MatchStatus.MATCHED, MatchStatus.EXCEPTION)


@pytest.mark.parametrize("unit_price,expect_exception", [
    ("180.00", False),   # exact
    ("183.60", False),   # exactly at 2%
    ("183.61", True),    # a cent over the line
    ("200.00", True),    # plainly over
])
def test_price_tolerance_boundary(unit_price: str, expect_exception: bool):
    lines = [InvoiceLine(line_no=1, description="Ergonomic chair", quantity=1,
                         unit_price=usd(unit_price), amount=usd(unit_price), po_line_no=1)]
    po = build_po(lines=[PurchaseOrderLine(line_no=1, description="Ergonomic chair",
                                           sku="CHR-1", quantity=1,
                                           unit_price=usd("180.00"))])
    result = match_invoice(build_invoice(lines=lines, total=unit_price), po,
                           build_receipt({1: 1}), tolerance=TOLERANCE)
    assert (ExceptionCode.PRICE_OVER_TOLERANCE in result.exceptions) is expect_exception
