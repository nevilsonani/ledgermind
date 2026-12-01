"""The invoice state machine and its money invariants.

Illegal transitions are the difference between a controlled workflow and a
pile of rows with a status column. Paying something that was never approved
has to be impossible in the domain, not merely absent from the UI.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from ledgermind.core.errors import IllegalStateTransitionError, ValidationError
from ledgermind.core.money import Money
from ledgermind.domain.invoices.models import (
    ExtractionField,
    ExtractionResult,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    assert_invoice_transition,
)

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


def invoice(status: InvoiceStatus = InvoiceStatus.RECEIVED, **overrides) -> Invoice:
    base = {"id": "inv_1", "tenant_id": "ten_1", "status": status,
            "invoice_number": "INV-1", "total": usd("500.00")}
    return Invoice(**{**base, **overrides})


class TestHappyPath:
    def test_the_touchless_route(self):
        # received -> extracting -> matching -> approved -> scheduled -> paid
        inv = invoice()
        for target in (InvoiceStatus.EXTRACTING, InvoiceStatus.MATCHING,
                       InvoiceStatus.APPROVED, InvoiceStatus.SCHEDULED, InvoiceStatus.PAID):
            inv.transition(target, now=NOW)
        assert inv.status is InvoiceStatus.PAID
        assert inv.paid_at == NOW

    def test_the_human_route(self):
        inv = invoice()
        for target in (InvoiceStatus.EXTRACTING, InvoiceStatus.MATCHING,
                       InvoiceStatus.PENDING_APPROVAL, InvoiceStatus.APPROVED):
            inv.transition(target, now=NOW)
        assert inv.status is InvoiceStatus.APPROVED

    def test_the_review_route_for_a_poor_scan(self):
        inv = invoice()
        inv.transition(InvoiceStatus.EXTRACTING, now=NOW)
        inv.transition(InvoiceStatus.NEEDS_REVIEW, now=NOW)
        inv.transition(InvoiceStatus.MATCHING, now=NOW)
        assert inv.status is InvoiceStatus.MATCHING


class TestIllegalTransitions:
    def test_an_unapproved_invoice_cannot_be_scheduled(self):
        # The single most important illegal move in the whole system.
        inv = invoice(InvoiceStatus.PENDING_APPROVAL)
        with pytest.raises(IllegalStateTransitionError) as caught:
            inv.transition(InvoiceStatus.SCHEDULED, now=NOW)
        assert caught.value.status_code == 409
        assert inv.status is InvoiceStatus.PENDING_APPROVAL  # unchanged

    def test_an_invoice_cannot_jump_straight_to_paid(self):
        with pytest.raises(IllegalStateTransitionError):
            invoice(InvoiceStatus.MATCHING).transition(InvoiceStatus.PAID, now=NOW)

    @pytest.mark.parametrize("terminal", [InvoiceStatus.PAID, InvoiceStatus.REJECTED,
                                          InvoiceStatus.VOID])
    def test_terminal_states_are_final(self, terminal: InvoiceStatus):
        inv = invoice(terminal)
        with pytest.raises(IllegalStateTransitionError):
            inv.transition(InvoiceStatus.APPROVED, now=NOW)

    def test_a_rejected_invoice_cannot_be_resurrected(self):
        with pytest.raises(IllegalStateTransitionError):
            invoice(InvoiceStatus.REJECTED).transition(InvoiceStatus.MATCHING, now=NOW)

    def test_the_error_lists_what_was_allowed(self):
        """A domain error has to be actionable, not just a refusal."""
        with pytest.raises(IllegalStateTransitionError) as caught:
            invoice(InvoiceStatus.APPROVED).transition(InvoiceStatus.MATCHING, now=NOW)
        details = caught.value.details
        assert details["from"] == "approved"
        assert details["to"] == "matching"
        assert "scheduled" in details["allowed"]

    def test_a_transition_to_the_current_state_is_a_no_op(self):
        # Re-delivery of the same job must not explode.
        inv = invoice(InvoiceStatus.APPROVED)
        inv.transition(InvoiceStatus.APPROVED, now=NOW)
        assert inv.status is InvoiceStatus.APPROVED


class TestOverridePath:
    def test_an_exception_can_be_overridden_to_approved(self):
        """EXCEPTION -> APPROVED is legal here *by design*.

        It is the core AP override: an authorised approver accepts a flagged
        invoice with their eyes open. The authority to use it lives in the
        approval service (``invoices:override``), not in the state machine --
        separating "is this move coherent" from "may you make it" keeps both
        checks simple enough to audit.
        """
        inv = invoice(InvoiceStatus.EXCEPTION)
        inv.transition(InvoiceStatus.APPROVED, now=NOW, reason="Overridden by controller")
        assert inv.status is InvoiceStatus.APPROVED
        assert "Overridden" in inv.decision_reason

    def test_an_exception_can_be_rejected(self):
        inv = invoice(InvoiceStatus.EXCEPTION)
        inv.transition(InvoiceStatus.REJECTED, now=NOW)
        assert inv.status is InvoiceStatus.REJECTED

    def test_an_exception_can_be_re_matched_after_a_correction(self):
        inv = invoice(InvoiceStatus.EXCEPTION)
        inv.transition(InvoiceStatus.MATCHING, now=NOW)
        assert inv.status is InvoiceStatus.MATCHING

    def test_a_scheduled_payment_can_be_pulled_back(self):
        # Cancelling a payment run before it leaves must not strand the invoice.
        inv = invoice(InvoiceStatus.SCHEDULED)
        inv.transition(InvoiceStatus.APPROVED, now=NOW, reason="Payment run cancelled")
        assert inv.status is InvoiceStatus.APPROVED


class TestStatusProperties:
    @pytest.mark.parametrize("status,terminal", [
        (InvoiceStatus.PAID, True), (InvoiceStatus.REJECTED, True),
        (InvoiceStatus.VOID, True), (InvoiceStatus.APPROVED, False),
        (InvoiceStatus.EXCEPTION, False),
    ])
    def test_terminal_and_open_are_opposites(self, status: InvoiceStatus, terminal: bool):
        assert status.is_terminal is terminal
        assert status.is_open is not terminal


class TestAmountInvariants:
    def test_lines_reconciling_to_the_total_validate(self):
        inv = invoice(total=usd("960.00"), lines=[
            InvoiceLine(1, "Chair", 4, usd("180.00"), usd("720.00")),
            InvoiceLine(2, "Lamp", 10, usd("24.00"), usd("240.00")),
        ])
        inv.validate_amounts()  # does not raise

    def test_lines_that_do_not_reconcile_are_rejected(self):
        # A transposed digit in one line is exactly what this catches.
        inv = invoice(total=usd("960.00"), lines=[
            InvoiceLine(1, "Chair", 4, usd("180.00"), usd("720.00")),
            InvoiceLine(2, "Lamp", 10, usd("24.00"), usd("420.00")),
        ])
        with pytest.raises(ValidationError, match="reconcile"):
            inv.validate_amounts()

    def test_a_one_cent_rounding_difference_per_line_is_tolerated(self):
        # Vendors round line tax differently; a cent per line is not fraud.
        inv = invoice(total=usd("960.02"), lines=[
            InvoiceLine(1, "Chair", 4, usd("180.00"), usd("720.01")),
            InvoiceLine(2, "Lamp", 10, usd("24.00"), usd("240.01")),
        ])
        inv.validate_amounts()

    def test_an_invoice_with_no_lines_skips_the_check(self):
        invoice(total=usd("500.00"), lines=[]).validate_amounts()

    def test_amount_defaults_to_zero_when_the_total_is_unknown(self):
        assert invoice(total=None).amount == Money.zero("USD")


class TestDatesAndApprovals:
    def test_due_date_is_derived_from_the_vendor_terms(self):
        inv = invoice(invoice_date=date(2026, 11, 2), due_date=None)
        inv.derive_due_date(30)
        assert inv.due_date == date(2026, 12, 2)

    def test_an_existing_due_date_is_never_overwritten(self):
        # The document's own due date beats a computed one.
        inv = invoice(invoice_date=date(2026, 11, 2), due_date=date(2026, 11, 16))
        inv.derive_due_date(30)
        assert inv.due_date == date(2026, 11, 16)

    def test_overdue_only_applies_to_open_invoices(self):
        overdue = invoice(InvoiceStatus.APPROVED, due_date=date(2026, 10, 1))
        assert overdue.is_overdue(date(2026, 11, 2))
        paid = invoice(InvoiceStatus.PAID, due_date=date(2026, 10, 1))
        assert not paid.is_overdue(date(2026, 11, 2))

    def test_days_to_due_can_be_negative(self):
        assert invoice(due_date=date(2026, 10, 28)).days_to_due(date(2026, 11, 2)) == -5

    def test_recording_the_same_approver_twice_does_not_duplicate(self):
        inv = invoice()
        inv.record_approval("usr_1", NOW)
        inv.record_approval("usr_1", NOW)
        assert inv.approved_by == ["usr_1"]

    def test_version_increments_on_every_mutation(self):
        # Drives optimistic concurrency, so it must move on every touch.
        inv = invoice()
        start = inv.version
        inv.transition(InvoiceStatus.EXTRACTING, now=NOW)
        inv.record_approval("usr_1", NOW)
        assert inv.version == start + 2


class TestExtractionResult:
    def test_low_confidence_is_detected_against_the_floor(self):
        result = ExtractionResult(fields={}, overall_confidence=0.55, model="offline")
        assert result.low_confidence(0.8)
        assert not result.low_confidence(0.5)

    def test_review_reasons_force_review_at_any_confidence(self):
        # A rules/model disagreement on the total is disqualifying even if the
        # numeric score looks fine.
        result = ExtractionResult(
            fields={"total": ExtractionField("500.00", 0.99)},
            overall_confidence=0.99, model="offline",
            needs_review_reasons=("rules and model disagree on total",),
        )
        assert result.low_confidence(0.8)


def test_transition_table_helper_is_usable_standalone():
    assert_invoice_transition(InvoiceStatus.APPROVED, InvoiceStatus.SCHEDULED)
    with pytest.raises(IllegalStateTransitionError):
        assert_invoice_transition(InvoiceStatus.RECEIVED, InvoiceStatus.PAID)
