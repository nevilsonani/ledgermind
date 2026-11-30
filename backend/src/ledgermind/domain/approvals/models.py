"""Approval requests and segregation of duties.

When policy says an invoice needs a human, an ``ApprovalRequest`` is raised and
routed to principals who hold the required role and a sufficient approval limit.
Two controls live here:

* **Segregation of duties (SoD):** the person who created or coded an invoice may
  not approve it. This is the single most important internal-financial control
  and is enforced in the domain, not left to the UI.
* **Approval limits:** an approver can only approve up to their personal limit;
  above it, the request escalates to a higher authority.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from ledgermind.core.errors import SegregationOfDutiesError, ValidationError
from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Principal, Role


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.CANCELLED}


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass(slots=True)
class ApprovalAction:
    actor_id: str
    decision: ApprovalDecision
    at: datetime
    note: str = ""


@dataclass(slots=True)
class ApprovalRequest:
    id: str
    tenant_id: str
    invoice_id: str
    amount: Money
    required_role: Role
    reason: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    # principals forbidden from approving this item (SoD): creator + coder
    forbidden_approver_ids: frozenset[str] = frozenset()
    actions: list[ApprovalAction] = field(default_factory=list)
    assigned_to: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    decided_at: datetime | None = None
    decided_by: str | None = None
    version: int = 1

    def can_approve(self, principal: Principal) -> tuple[bool, str]:
        """Return (allowed, reason-if-not)."""
        if self.status is not ApprovalStatus.PENDING and self.status is not ApprovalStatus.ESCALATED:
            return False, f"request is {self.status.value}"
        if principal.id in self.forbidden_approver_ids:
            return False, "segregation of duties: you created or coded this invoice"
        if principal.role.rank < self.required_role.rank:
            return False, f"requires {self.required_role.value} or higher"
        if principal.approval_limit_minor is not None and self.amount.minor > principal.approval_limit_minor:
            return False, "amount exceeds your approval limit"
        return True, ""

    def approve(self, principal: Principal, now: datetime, note: str = "") -> None:
        allowed, why = self.can_approve(principal)
        if not allowed:
            if "segregation" in why:
                raise SegregationOfDutiesError(why, details={"approval_id": self.id})
            raise ValidationError(why, details={"approval_id": self.id})
        self.actions.append(ApprovalAction(principal.id, ApprovalDecision.APPROVE, now, note))
        self.status = ApprovalStatus.APPROVED
        self.decided_at = now
        self.decided_by = principal.id
        self.version += 1

    def reject(self, principal: Principal, now: datetime, note: str = "") -> None:
        if self.status.is_terminal:
            raise ValidationError(f"request is already {self.status.value}")
        self.actions.append(ApprovalAction(principal.id, ApprovalDecision.REJECT, now, note))
        self.status = ApprovalStatus.REJECTED
        self.decided_at = now
        self.decided_by = principal.id
        self.version += 1

    def escalate(self, to_role: Role, now: datetime) -> None:
        self.required_role = to_role
        self.status = ApprovalStatus.ESCALATED
        self.version += 1

    def cancel(self, now: datetime) -> None:
        if self.status.is_terminal:
            return
        self.status = ApprovalStatus.CANCELLED
        self.decided_at = now
        self.version += 1
