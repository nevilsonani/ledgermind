"""Field extraction from invoice documents.

The rules engine is the default path and must be honest about what it did not
find: a confidently *wrong* amount is far worse than an admitted uncertainty,
because the first gets auto-approved and the second gets a human.
"""

from __future__ import annotations

from datetime import date

import pytest

from ledgermind.application.extraction.deterministic import (
    detect_currency,
    extract_invoice_text,
    parse_amount,
    parse_date,
)
from ledgermind.application.extraction.service import ExtractionService

CLEAN = """NORTHWIND INDUSTRIAL SUPPLY CO.

INVOICE

Invoice Number: INV-2026-00417
Invoice Date: 2026-01-14
Purchase Order #: PO-1001
Terms: Net 30

Bill To: Acme Corp, Accounts Payable

Description                           Qty      Unit Price        Amount
Steel shelving unit                     6         210.00         1260.00
Safety gloves (box of 50)              20          18.50          370.00

                                            Total Due:       $1630.00
"""

ILLEGIBLE = """
scan quality poor -- please resubmit
~~~~~~~~~~~~~~~~
[unreadable]
"""


class TestCleanDocument:
    def test_every_header_field_is_found(self):
        parsed = extract_invoice_text(CLEAN)
        values = {name: field.value for name, field in parsed.fields.items()}
        assert values["invoice_number"] == "INV-2026-00417"
        assert values["po_number"] == "PO-1001"
        assert values["total"] == "1630.00"
        assert values["invoice_date"] == "2026-01-14"

    def test_vendor_name_comes_from_the_letterhead_not_the_bill_to(self):
        # "Bill To: Acme Corp" is *us*. Treating it as the vendor would route
        # every invoice to a single phantom supplier.
        parsed = extract_invoice_text(CLEAN)
        vendor = parsed.fields["vendor_name"].value.lower()
        assert "northwind" in vendor
        assert "acme" not in vendor

    def test_confidence_is_high_for_a_clean_document(self):
        assert extract_invoice_text(CLEAN).confidence >= 0.85

    def test_line_items_are_extracted_with_exact_money(self):
        parsed = extract_invoice_text(CLEAN)
        assert len(parsed.lines) == 2
        assert parsed.lines[0].amount.minor == 126_000
        assert parsed.lines[0].quantity == 6
        assert parsed.lines[1].unit_price.minor == 1850

    def test_lines_reconcile_to_the_header_total(self):
        parsed = extract_invoice_text(CLEAN)
        lines_total = sum(line.amount.minor for line in parsed.lines)
        assert lines_total == parse_amount("1630.00", "USD").minor


class TestLowQualityDocument:
    def test_an_unreadable_document_reports_low_confidence(self):
        parsed = extract_invoice_text(ILLEGIBLE)
        assert parsed.confidence < 0.3

    def test_it_declines_rather_than_inventing_an_amount(self):
        # The failure mode to avoid: a plausible-looking total with nothing
        # behind it. Absent is correct; fabricated is a payment error.
        parsed = extract_invoice_text(ILLEGIBLE)
        assert "total" not in parsed.fields or not parsed.fields["total"].value

    def test_empty_input_does_not_raise(self):
        assert extract_invoice_text("").confidence == 0.0


class TestIdentifierDiscipline:
    def test_the_label_word_is_not_captured_as_the_number(self):
        # "Invoice Number:\nINV-1" - a greedy \s* jumps the newline and
        # captures the next label instead of the value.
        text = "ACME LTD\nInvoice\nNumber: INV-77\nTotal Due: 10.00\n"
        parsed = extract_invoice_text(text)
        captured = parsed.fields.get("invoice_number")
        assert captured is None or captured.value.lower() not in ("invoice", "number")

    def test_a_po_like_substring_inside_a_word_is_not_a_po_number(self):
        # "Portland" contains "po"; a case-insensitive bare-token match on
        # \bPO\w+ happily returns "rtland".
        text = ("ACME LTD\nInvoice Number: INV-5\n"
                "Ship To: Portland Warehouse\nTotal Due: 50.00\n")
        parsed = extract_invoice_text(text)
        po = parsed.fields.get("po_number")
        assert po is None or any(ch.isdigit() for ch in po.value)

    def test_identifiers_must_contain_a_digit(self):
        text = "ACME LTD\nInvoice Number: NOTANUMBER\nTotal Due: 10.00\n"
        parsed = extract_invoice_text(text)
        assert "invoice_number" not in parsed.fields


class TestPrimitives:
    @pytest.mark.parametrize("text,expected", [
        ("Total Due: $1,234.56", "USD"),
        ("Total: EUR 500.00", "EUR"),
        ("Amount: £99.00", "GBP"),
        ("Total: 1000", "USD"),  # unmarked defaults to the base currency
    ])
    def test_currency_detection(self, text: str, expected: str):
        assert detect_currency(text) == expected

    @pytest.mark.parametrize("raw,minor", [
        ("1,234.56", 123_456),
        ("$1234.56", 123_456),
        ("1234", 123_400),
        ("0.01", 1),
    ])
    def test_amount_parsing(self, raw: str, minor: int):
        assert parse_amount(raw, "USD").minor == minor

    def test_unparseable_amount_returns_none_rather_than_zero(self):
        # Zero is a *value*; a silent 0.00 total would sail under any ceiling
        # and be auto-approved.
        assert parse_amount("not an amount", "USD") is None

    @pytest.mark.parametrize("raw,expected", [
        ("2026-01-14", date(2026, 1, 14)),
        ("14/01/2026", date(2026, 1, 14)),
        ("Jan 14, 2026", date(2026, 1, 14)),
        ("14 January 2026", date(2026, 1, 14)),
    ])
    def test_date_parsing_handles_common_formats(self, raw: str, expected: date):
        assert parse_date(raw) == expected

    def test_unparseable_date_returns_none(self):
        assert parse_date("sometime next week") is None


class TestContentHash:
    def test_identical_documents_hash_identically(self):
        assert ExtractionService.content_hash(CLEAN) == ExtractionService.content_hash(CLEAN)

    def test_a_single_changed_digit_changes_the_hash(self):
        # The hash is the exact-resubmission guard, so it must not be fuzzy.
        altered = CLEAN.replace("1630.00", "1630.01")
        assert ExtractionService.content_hash(CLEAN) != ExtractionService.content_hash(altered)

    def test_hash_is_hex_and_fixed_length(self):
        digest = ExtractionService.content_hash(CLEAN)
        assert len(digest) == 64
        assert all(ch in "0123456789abcdef" for ch in digest)


class TestRulesOnlyService:
    """With the offline provider there is no model, so the service runs rules only."""

    async def test_extract_produces_a_usable_result_without_any_model(self):
        service = ExtractionService(None, confidence_floor=0.8)
        outcome = await service.extract(CLEAN)
        assert outcome.confidence >= 0.8
        assert outcome.result.fields["invoice_number"].value == "INV-2026-00417"
        assert outcome.result.model

    async def test_low_quality_input_is_marked_for_review(self):
        service = ExtractionService(None, confidence_floor=0.8)
        outcome = await service.extract(ILLEGIBLE)
        assert outcome.result.low_confidence(0.8)
