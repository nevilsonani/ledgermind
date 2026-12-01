"""Duplicate and fraud detection.

Duplicate payment is the single largest source of recoverable AP loss, and
vendor bank-change fraud is the most expensive per incident. Both are caught
here, before an invoice can reach the automated approval path.
"""

from __future__ import annotations

from datetime import date

import pytest

from ledgermind.core.money import Money
from ledgermind.domain.risk.engine import (
    PriorInvoice,
    RiskCode,
    RiskSeverity,
    VendorHistory,
    assess_risk,
)


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


def prior(*, id="inv_prior", number="INV-100", vendor="ven_1", amount="500.00",
          when=date(2026, 10, 1), po=None, status="paid") -> PriorInvoice:
    return PriorInvoice(id=id, invoice_number=number, vendor_id=vendor,
                        amount_minor=usd(amount).minor, currency="USD",
                        invoice_date=when, po_number=po, status=status)


def established(**overrides) -> VendorHistory:
    base = {"is_new": False, "is_active": True, "bank_recently_changed": False,
            "paid_count": 12, "mean_amount_minor": usd("800.00").minor,
            "max_amount_minor": usd("2000.00").minor}
    return VendorHistory(**{**base, **overrides})


def assess(*, number="INV-200", amount="500.00", vendor="ven_1", po=None,
           when=date(2026, 11, 2), weekday=0, priors=None, history=None):
    return assess_risk(
        amount=usd(amount), invoice_number=number, vendor_id=vendor, po_number=po,
        invoice_date=when, submitted_weekday=weekday, priors=priors or [],
        vendor_history=history if history is not None else established(),
    )


class TestDuplicates:
    def test_identical_invoice_number_for_the_same_vendor_is_critical(self):
        result = assess(number="INV-100", priors=[prior(number="INV-100")])
        signal = next(s for s in result.signals if s.code is RiskCode.EXACT_DUPLICATE)
        assert signal.severity is RiskSeverity.CRITICAL
        assert result.has_blocking
        assert signal.evidence["duplicate_of"] == "inv_prior"

    def test_number_comparison_ignores_formatting(self):
        # "INV-100", "inv 100" and "inv/100" are the same invoice to a human,
        # and a vendor re-sending with different punctuation is common.
        for variant in ("inv100", "INV 100", "inv/100", "Inv-100"):
            result = assess(number=variant, priors=[prior(number="INV-100")])
            assert any(s.code is RiskCode.EXACT_DUPLICATE for s in result.signals), variant

    def test_same_number_from_a_different_vendor_is_not_a_duplicate(self):
        # Two vendors both numbering from 1 is normal; flagging it would make
        # the signal useless.
        result = assess(number="INV-100", vendor="ven_2", priors=[prior(number="INV-100",
                                                                       vendor="ven_1")])
        assert not any(s.code is RiskCode.EXACT_DUPLICATE for s in result.signals)

    def test_rejected_and_void_priors_are_ignored(self):
        # Re-submitting a corrected invoice after a rejection must be allowed,
        # otherwise the rejection is a permanent block on that number.
        for status in ("rejected", "void"):
            result = assess(number="INV-100", priors=[prior(number="INV-100", status=status)])
            assert not any(s.code is RiskCode.EXACT_DUPLICATE for s in result.signals), status

    def test_same_vendor_same_amount_near_date_is_a_fuzzy_duplicate(self):
        # The re-issued-with-a-new-number case: the amount and vendor give it away.
        result = assess(number="INV-999", amount="500.00",
                        priors=[prior(number="INV-100", amount="500.00",
                                      when=date(2026, 10, 20))])
        signal = next(s for s in result.signals if s.code is RiskCode.FUZZY_DUPLICATE)
        assert signal.severity is RiskSeverity.HIGH
        assert result.has_blocking

    def test_fuzzy_duplicate_respects_the_lookback_window(self):
        result = assess(number="INV-999", amount="500.00", when=date(2026, 11, 2),
                        priors=[prior(amount="500.00", when=date(2024, 1, 1))])
        assert not any(s.code is RiskCode.FUZZY_DUPLICATE for s in result.signals)

    def test_an_exact_duplicate_suppresses_the_fuzzy_check(self):
        # Reporting the same problem twice makes the queue harder to read.
        result = assess(number="INV-100", amount="500.00",
                        priors=[prior(number="INV-100", amount="500.00")])
        codes = [s.code for s in result.signals]
        assert RiskCode.EXACT_DUPLICATE in codes
        assert RiskCode.FUZZY_DUPLICATE not in codes

    def test_the_same_po_billed_twice_is_flagged(self):
        result = assess(number="INV-201", po="PO-1001",
                        priors=[prior(number="INV-200", po="PO-1001")])
        signal = next(s for s in result.signals if s.code is RiskCode.DUPLICATE_PO_BILLING)
        assert signal.evidence["prior_count"] == 1

    def test_repeat_po_billing_withholds_automation_without_rejecting(self):
        """A second invoice against one PO is legitimate (split delivery,
        milestone billing) *or* double-billing, and this signal alone cannot
        tell which. So it withholds the automated path and asks a human --
        but at MEDIUM, not CRITICAL, so it never rejects outright the way a
        confirmed duplicate does."""
        result = assess(number="INV-201", po="PO-1001",
                        priors=[prior(number="INV-200", po="PO-1001")])
        signal = next(s for s in result.signals if s.code is RiskCode.DUPLICATE_PO_BILLING)
        assert signal.severity is RiskSeverity.MEDIUM
        assert signal.severity.blocks_straight_through
        assert result.max_severity is not RiskSeverity.CRITICAL


class TestVendorFraudSignals:
    def test_unverified_bank_change_is_critical(self):
        # The highest-value attack in AP: redirect a real invoice to a new account.
        result = assess(history=established(bank_recently_changed=True))
        signal = next(s for s in result.signals if s.code is RiskCode.VENDOR_BANK_CHANGED)
        assert signal.severity is RiskSeverity.CRITICAL
        assert result.has_blocking

    def test_inactive_vendor_is_flagged(self):
        result = assess(history=established(is_active=False))
        assert any(s.code is RiskCode.UNUSUAL_VENDOR_INACTIVE for s in result.signals)

    def test_large_first_payment_to_a_new_vendor_is_flagged(self):
        result = assess(amount="75000.00",
                        history=VendorHistory(is_new=True, is_active=True,
                                              bank_recently_changed=False, paid_count=0,
                                              mean_amount_minor=0, max_amount_minor=0))
        assert any(s.code is RiskCode.NEW_VENDOR_LARGE_PAYMENT for s in result.signals)

    def test_small_first_payment_to_a_new_vendor_is_not_flagged(self):
        result = assess(amount="90.00",
                        history=VendorHistory(is_new=True, is_active=True,
                                              bank_recently_changed=False, paid_count=0,
                                              mean_amount_minor=0, max_amount_minor=0))
        assert not any(s.code is RiskCode.NEW_VENDOR_LARGE_PAYMENT for s in result.signals)

    def test_amount_far_above_this_vendors_history_is_flagged(self):
        # Historical max 2000; 25000 is an order of magnitude out of character.
        result = assess(amount="25000.00", history=established())
        assert any(s.code is RiskCode.AMOUNT_ANOMALY for s in result.signals)

    def test_anomaly_detection_needs_enough_history_to_mean_anything(self):
        # Two prior payments is not a baseline; calling an outlier here would
        # flag every vendor's third invoice.
        result = assess(amount="25000.00", history=established(paid_count=2))
        assert not any(s.code is RiskCode.AMOUNT_ANOMALY for s in result.signals)

    def test_no_vendor_history_produces_no_vendor_signals(self):
        result = assess(history=None)
        vendor_codes = {RiskCode.VENDOR_BANK_CHANGED, RiskCode.UNUSUAL_VENDOR_INACTIVE,
                        RiskCode.NEW_VENDOR_LARGE_PAYMENT, RiskCode.AMOUNT_ANOMALY}
        assert not any(s.code in vendor_codes for s in result.signals)


class TestThresholdGaming:
    @pytest.mark.parametrize("amount,flagged", [
        ("9950.00", True),    # just under the 10,000 tier
        ("9000.00", False),   # comfortably under; no pattern
        ("10000.00", False),  # at the threshold, so not avoiding it
        ("10500.00", False),  # above it
    ])
    def test_amounts_hugging_an_approval_threshold(self, amount: str, flagged: bool):
        result = assess(amount=amount, history=established(max_amount_minor=usd("50000.00").minor))
        assert any(s.code is RiskCode.THRESHOLD_GAMING for s in result.signals) is flagged

    def test_threshold_gaming_alone_does_not_block(self):
        # One invoice near a threshold is weak evidence; it informs a reviewer
        # rather than stopping a payment.
        result = assess(amount="9950.00", history=established(max_amount_minor=usd("50000.00").minor))
        signal = next(s for s in result.signals if s.code is RiskCode.THRESHOLD_GAMING)
        assert signal.severity is RiskSeverity.LOW
        assert not result.has_blocking


class TestAssessmentAggregate:
    def test_a_clean_invoice_produces_no_signals(self):
        result = assess()
        assert result.signals == ()
        assert not result.has_blocking
        assert result.codes == ()

    def test_max_severity_is_the_worst_signal(self):
        result = assess(number="INV-100", priors=[prior(number="INV-100")],
                        history=established(bank_recently_changed=True))
        assert result.max_severity is RiskSeverity.CRITICAL

    def test_codes_are_plain_strings_for_storage(self):
        result = assess(history=established(bank_recently_changed=True))
        assert "vendor_bank_changed" in result.codes
        assert all(isinstance(code, str) for code in result.codes)

    def test_signals_serialise_for_the_api(self):
        payload = assess(history=established(bank_recently_changed=True)).signals[0].to_dict()
        assert payload["code"] == "vendor_bank_changed"
        assert payload["severity"] == "critical"
        assert payload["reason"]

    def test_weekend_submission_is_informational_only(self):
        result = assess(weekday=6)
        signal = next(s for s in result.signals if s.code is RiskCode.WEEKEND_SUBMISSION)
        assert signal.severity is RiskSeverity.INFO
        assert not result.has_blocking

    def test_severity_blocking_thresholds(self):
        assert not RiskSeverity.INFO.blocks_straight_through
        assert not RiskSeverity.LOW.blocks_straight_through
        assert RiskSeverity.HIGH.blocks_straight_through
        assert RiskSeverity.CRITICAL.blocks_straight_through
