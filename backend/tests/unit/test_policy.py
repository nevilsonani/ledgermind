"""Spend policy: the gate between "the system decided" and "a human decided".

The straight-through path is the product's whole value, and also its whole
risk. These tests pin down that it opens only when every condition holds, and
that each failing condition is named in the reasons -- an approver who cannot
see why they were asked will approve on autopilot.
"""

from __future__ import annotations

import pytest

from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Role
from ledgermind.domain.invoices.models import Invoice
from ledgermind.domain.policy.models import (
    ApprovalOutcome,
    ApprovalTier,
    SpendPolicy,
    evaluate_policy,
)


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


POLICY = SpendPolicy(
    tenant_id="ten_1",
    currency="USD",
    approval_tiers=(
        ApprovalTier(min_amount=usd("0.00"), role=Role.AP_MANAGER),
        ApprovalTier(min_amount=usd("10000.00"), role=Role.CONTROLLER),
        ApprovalTier(min_amount=usd("50000.00"), role=Role.OWNER),
    ),
    require_po_at_or_above=usd("5000.00"),
    blocked_gl_codes=frozenset({"9999"}),
    require_approved_vendor=True,
    auto_approve_ceiling=usd("1000.00"),
)


def invoice(*, total: str = "250.00", currency: str = "USD", po: str | None = "PO-1",
            gl: str | None = "6000") -> Invoice:
    return Invoice(id="inv_1", tenant_id="ten_1", vendor_id="ven_1", invoice_number="INV-1",
                   po_number=po, currency=currency, gl_code=gl,
                   total=Money.from_major(total, currency))


CLEAN = {"vendor_is_approved": True, "match_is_clean": True,
         "has_blocking_risk": False, "extraction_confident": True}


class TestStraightThrough:
    def test_small_clean_invoice_is_auto_approved(self):
        decision = evaluate_policy(invoice(total="250.00"), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.STRAIGHT_THROUGH
        assert decision.required_role is None
        assert not decision.requires_human
        assert any("ceiling" in r for r in decision.reasons)

    def test_exactly_at_the_ceiling_is_still_auto_approved(self):
        # Inclusive boundary: a 1000.00 ceiling means 1000.00 passes.
        assert evaluate_policy(invoice(total="1000.00"), POLICY,
                               **CLEAN).outcome is ApprovalOutcome.STRAIGHT_THROUGH

    def test_a_cent_over_the_ceiling_needs_a_human(self):
        decision = evaluate_policy(invoice(total="1000.01"), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.REQUIRES_APPROVAL
        assert any("ceiling" in r for r in decision.reasons)

    @pytest.mark.parametrize("flag", ["vendor_is_approved", "match_is_clean", "extraction_confident"])
    def test_any_single_failing_condition_closes_the_automated_path(self, flag: str):
        context = {**CLEAN, flag: False}
        decision = evaluate_policy(invoice(total="250.00"), POLICY, **context)
        assert decision.outcome is not ApprovalOutcome.STRAIGHT_THROUGH

    def test_blocking_risk_closes_the_automated_path(self):
        decision = evaluate_policy(invoice(total="250.00"), POLICY,
                                   **{**CLEAN, "has_blocking_risk": True})
        assert decision.outcome is ApprovalOutcome.REQUIRES_APPROVAL
        assert any("risk" in r for r in decision.reasons)

    def test_straight_through_can_be_disabled_outright(self):
        # A tenant in its first month, or under audit, turns automation off.
        manual = SpendPolicy(tenant_id="ten_1", currency="USD",
                             auto_approve_ceiling=usd("1000.00"),
                             allow_straight_through=False)
        assert evaluate_policy(invoice(total="10.00"), manual,
                               **CLEAN).outcome is ApprovalOutcome.REQUIRES_APPROVAL

    def test_no_ceiling_configured_means_nothing_is_automatic(self):
        # A missing ceiling must fail closed, not default to unlimited.
        no_ceiling = SpendPolicy(tenant_id="ten_1", currency="USD", auto_approve_ceiling=None)
        assert evaluate_policy(invoice(total="1.00"), no_ceiling,
                               **CLEAN).outcome is ApprovalOutcome.REQUIRES_APPROVAL


class TestBlocking:
    def test_unapproved_vendor_is_blocked_not_merely_escalated(self):
        # Paying a vendor nobody onboarded is the thing to stop, not to queue.
        decision = evaluate_policy(invoice(total="250.00"), POLICY,
                                   **{**CLEAN, "vendor_is_approved": False})
        assert decision.outcome is ApprovalOutcome.BLOCKED
        assert any("vendor" in v for v in decision.violations)

    def test_blocked_gl_code_is_blocked(self):
        decision = evaluate_policy(invoice(gl="9999"), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.BLOCKED
        assert any("9999" in v for v in decision.violations)

    def test_large_invoice_without_a_po_is_blocked(self):
        # No-PO spend above the threshold is how unbudgeted commitments appear.
        decision = evaluate_policy(invoice(total="7500.00", po=None), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.BLOCKED
        assert any("purchase order" in v for v in decision.violations)

    def test_small_invoice_without_a_po_is_fine(self):
        assert evaluate_policy(invoice(total="120.00", po=None), POLICY,
                               **CLEAN).outcome is ApprovalOutcome.STRAIGHT_THROUGH

    def test_violations_are_reported_together(self):
        decision = evaluate_policy(invoice(total="7500.00", po=None, gl="9999"), POLICY,
                                   **{**CLEAN, "vendor_is_approved": False})
        assert decision.outcome is ApprovalOutcome.BLOCKED
        assert len(decision.violations) == 3


class TestApprovalTiers:
    @pytest.mark.parametrize("amount,expected", [
        ("1500.00", Role.AP_MANAGER),
        ("9999.99", Role.AP_MANAGER),
        ("10000.00", Role.CONTROLLER),
        ("49999.99", Role.CONTROLLER),
        ("50000.00", Role.OWNER),
        ("250000.00", Role.OWNER),
    ])
    def test_the_highest_met_tier_applies(self, amount: str, expected: Role):
        decision = evaluate_policy(invoice(total=amount), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.REQUIRES_APPROVAL
        assert decision.required_role is expected

    def test_required_role_is_named_in_the_reasons(self):
        decision = evaluate_policy(invoice(total="25000.00"), POLICY, **CLEAN)
        assert any("controller" in r for r in decision.reasons)

    def test_tier_order_in_the_tuple_does_not_matter(self):
        shuffled = SpendPolicy(
            tenant_id="ten_1", currency="USD", auto_approve_ceiling=usd("1000.00"),
            approval_tiers=(ApprovalTier(usd("50000.00"), Role.OWNER),
                            ApprovalTier(usd("0.00"), Role.AP_MANAGER),
                            ApprovalTier(usd("10000.00"), Role.CONTROLLER)),
        )
        assert evaluate_policy(invoice(total="60000.00"), shuffled,
                               **CLEAN).required_role is Role.OWNER


class TestForeignCurrency:
    def test_a_foreign_currency_invoice_always_needs_a_human(self):
        # The ceiling is denominated in the base currency; comparing across
        # currencies would mean inventing an FX rate.
        decision = evaluate_policy(invoice(total="10.00", currency="EUR"), POLICY, **CLEAN)
        assert decision.outcome is ApprovalOutcome.REQUIRES_APPROVAL
        assert any("currency" in r for r in decision.reasons)

    def test_foreign_currency_escalates_to_controller(self):
        decision = evaluate_policy(invoice(total="10.00", currency="EUR"), POLICY, **CLEAN)
        assert decision.required_role is Role.CONTROLLER


class TestSerialisation:
    def test_decision_round_trips_to_a_dict_for_storage(self):
        payload = evaluate_policy(invoice(total="25000.00"), POLICY, **CLEAN).to_dict()
        assert payload["outcome"] == "requires_approval"
        assert payload["required_role"] == "controller"
        assert isinstance(payload["reasons"], list)
