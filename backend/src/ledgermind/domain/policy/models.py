"""Spend policy: the rules that decide how an invoice must be approved.

A policy is a tenant-configured set of rules evaluated against an invoice to
produce an **approval requirement**: who must approve, and whether the invoice
is eligible for straight-through (automated) processing. Keeping this as data +
a pure evaluator means finance owns the risk appetite -- thresholds, required
approvers, blocked categories -- without engineering changes, and every decision
is explainable ("routed to Controller because amount > $10,000").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Role
from ledgermind.domain.invoices.models import Invoice


class RuleKind(StrEnum):
    APPROVAL_THRESHOLD = "approval_threshold"   # amount >= X requires role Y
    REQUIRE_PO = "require_po"                    # amount >= X must have a PO
    BLOCK_GL = "block_gl"                        # certain GL codes are disallowed
    VENDOR_ALLOWLIST = "vendor_allowlist"        # only approved vendors
    DUPLICATE_BLOCK = "duplicate_block"          # never auto-pay a duplicate


@dataclass(frozen=True, slots=True)
class ApprovalTier:
    """Amount at/above ``min_amount`` needs an approver holding ``role`` (or higher)."""

    min_amount: Money
    role: Role


@dataclass(frozen=True, slots=True)
class SpendPolicy:
    tenant_id: str
    currency: str
    # Ordered low->high. The highest tier whose threshold the amount meets applies.
    approval_tiers: tuple[ApprovalTier, ...] = ()
    require_po_at_or_above: Money | None = None
    blocked_gl_codes: frozenset[str] = frozenset()
    require_approved_vendor: bool = True
    auto_approve_ceiling: Money | None = None   # straight-through limit
    allow_straight_through: bool = True

    def required_role(self, amount: Money) -> Role:
        role = Role.AP_MANAGER
        for tier in sorted(self.approval_tiers, key=lambda t: t.min_amount.minor):
            if amount >= tier.min_amount:
                role = tier.role
        return role


class ApprovalOutcome(StrEnum):
    STRAIGHT_THROUGH = "straight_through"   # eligible for automated approval
    REQUIRES_APPROVAL = "requires_approval"
    BLOCKED = "blocked"                     # policy forbids payment outright


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    outcome: ApprovalOutcome
    required_role: Role | None
    reasons: tuple[str, ...]
    violations: tuple[str, ...] = ()

    @property
    def requires_human(self) -> bool:
        return self.outcome is not ApprovalOutcome.STRAIGHT_THROUGH

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome.value,
            "required_role": self.required_role.value if self.required_role else None,
            "reasons": list(self.reasons),
            "violations": list(self.violations),
        }


def evaluate_policy(
    invoice: Invoice,
    policy: SpendPolicy,
    *,
    vendor_is_approved: bool,
    match_is_clean: bool,
    has_blocking_risk: bool,
    extraction_confident: bool,
) -> PolicyDecision:
    """Decide how this invoice must be approved. Pure function.

    The straight-through path is intentionally conservative: an invoice may be
    auto-approved only if it is within the ceiling, from an approved vendor, with
    a clean match, no blocking risk flag, and confident extraction. Any doubt
    routes to a human -- the whole product promise is "automate the easy 80% and
    escalate the rest", not "auto-pay everything".
    """
    amount = invoice.amount
    reasons: list[str] = []
    violations: list[str] = []

    if amount.currency != policy.currency:
        # cross-currency invoices always need a human for FX confirmation
        reasons.append(f"invoice currency {amount.currency} differs from base {policy.currency}")

    if policy.require_approved_vendor and not vendor_is_approved:
        violations.append("vendor is not approved/active")

    if invoice.gl_code and invoice.gl_code in policy.blocked_gl_codes:
        violations.append(f"GL code {invoice.gl_code} is blocked by policy")

    if policy.require_po_at_or_above is not None and policy.require_po_at_or_above.currency == amount.currency:
        if amount >= policy.require_po_at_or_above and not invoice.po_number:
            violations.append(f"amount {amount} requires a purchase order")

    required_role = policy.required_role(amount) if amount.currency == policy.currency else Role.CONTROLLER

    if violations:
        return PolicyDecision(ApprovalOutcome.BLOCKED, required_role, tuple(reasons), tuple(violations))

    # Straight-through eligibility.
    ceiling = policy.auto_approve_ceiling
    within_ceiling = ceiling is not None and ceiling.currency == amount.currency and amount <= ceiling
    eligible = (
        policy.allow_straight_through and within_ceiling and vendor_is_approved
        and match_is_clean and not has_blocking_risk and extraction_confident
        and amount.currency == policy.currency
    )
    if eligible:
        reasons.append(f"amount {amount} within auto-approval ceiling {ceiling}")
        reasons.append("clean three-way match, approved vendor, no risk flags, confident extraction")
        return PolicyDecision(ApprovalOutcome.STRAIGHT_THROUGH, None, tuple(reasons))

    # Needs a human; say precisely why.
    if not within_ceiling:
        reasons.append(f"amount {amount} exceeds auto-approval ceiling")
    if not match_is_clean:
        reasons.append("match exception present")
    if has_blocking_risk:
        reasons.append("risk flag present")
    if not extraction_confident:
        reasons.append("low extraction confidence")
    reasons.append(f"requires approval by {required_role.value} or higher")
    return PolicyDecision(ApprovalOutcome.REQUIRES_APPROVAL, required_role, tuple(reasons))
