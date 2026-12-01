"""Roles, scopes, approval limits and segregation of duties.

These four together are the authorisation model. Scope says *what kind* of
action you may take; role rank says whose decisions you may make; the approval
limit caps *how much* you may commit; segregation of duties says you may not
approve your own work. All four are enforced in the domain, so no route or UI
can forget one.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ledgermind.core.errors import (
    PermissionDeniedError,
    SegregationOfDutiesError,
    TenantIsolationError,
    ValidationError,
)
from ledgermind.core.money import Money
from ledgermind.domain.approvals.models import ApprovalRequest, ApprovalStatus
from ledgermind.domain.identity.models import Principal, Role, Scope, scopes_for

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


def who(role: Role, *, actor_id: str = "usr_1", tenant: str = "ten_1",
        limit: int | None = None, scopes: frozenset[Scope] | None = None) -> Principal:
    return Principal(id=actor_id, tenant_id=tenant, kind="user", role=role,
                     email=f"{actor_id}@test.example", display_name=actor_id,
                     granted_scopes=scopes or frozenset(), approval_limit_minor=limit)


def request(*, amount: str = "5000.00", required: Role = Role.AP_MANAGER,
            forbidden: frozenset[str] = frozenset(),
            status: ApprovalStatus = ApprovalStatus.PENDING) -> ApprovalRequest:
    return ApprovalRequest(id="apr_1", tenant_id="ten_1", invoice_id="inv_1",
                           amount=usd(amount), required_role=required,
                           reason="amount above auto-approval ceiling", status=status,
                           forbidden_approver_ids=forbidden)


class TestRoleHierarchy:
    def test_the_approval_chain_is_strictly_ordered(self):
        """Every role that *can* approve must have a distinct rank.

        Rank only decides whose approval tier you may satisfy, so a tie
        between two roles matters only if both can approve. AP_CLERK and
        AUDITOR deliberately share a rank -- they sit on different axes (one
        writes, one reads) and neither holds ``invoices:approve``, so the
        scope gate stops both long before rank is consulted.
        """
        chain = [Role.APPROVER, Role.AP_MANAGER, Role.CONTROLLER, Role.ADMIN, Role.OWNER]
        ranks = [role.rank for role in chain]
        assert ranks == sorted(ranks)
        assert len(set(ranks)) == len(ranks)

    def test_roles_sharing_a_rank_cannot_approve(self):
        by_rank: dict[int, list[Role]] = {}
        for role in Role:
            by_rank.setdefault(role.rank, []).append(role)
        for rank, roles in by_rank.items():
            if len(roles) > 1:
                for role in roles:
                    assert not who(role).has(Scope.INVOICES_APPROVE), (
                        f"{role.value} shares rank {rank} and can approve")

    def test_owner_outranks_everyone(self):
        assert all(Role.OWNER.rank >= role.rank for role in Role)


class TestScopeAssignment:
    def test_a_clerk_may_enter_invoices_but_not_approve_them(self):
        """The core separation in AP: data entry and approval are different jobs.

        If one role could do both, a single compromised account could create
        and pay an invoice to itself.
        """
        clerk = who(Role.AP_CLERK)
        assert clerk.has(Scope.INVOICES_WRITE)
        assert not clerk.has(Scope.INVOICES_APPROVE)
        assert not clerk.has(Scope.PAYMENTS_EXECUTE)

    def test_an_approver_may_approve_but_not_move_money(self):
        approver = who(Role.APPROVER)
        assert approver.has(Scope.INVOICES_APPROVE)
        assert not approver.has(Scope.PAYMENTS_EXECUTE)

    def test_an_ap_manager_may_both_approve_and_pay(self):
        manager = who(Role.AP_MANAGER)
        assert manager.has(Scope.INVOICES_APPROVE)
        assert manager.has(Scope.PAYMENTS_EXECUTE)

    def test_an_auditor_can_read_everything_and_write_nothing(self):
        auditor = who(Role.AUDITOR)
        assert auditor.has(Scope.AUDIT_READ)
        assert auditor.has(Scope.INVOICES_READ)
        for scope in (Scope.INVOICES_WRITE, Scope.INVOICES_APPROVE,
                      Scope.PAYMENTS_EXECUTE, Scope.VENDORS_WRITE):
            assert not auditor.has(scope), scope

    def test_a_viewer_cannot_read_the_audit_log(self):
        # The audit log names who did what; it is not general-purpose reading.
        assert not who(Role.VIEWER).has(Scope.AUDIT_READ)

    def test_overriding_an_exception_is_rarer_than_approving(self):
        assert not who(Role.APPROVER).has(Scope.INVOICES_OVERRIDE)
        assert who(Role.CONTROLLER).has(Scope.INVOICES_OVERRIDE)

    def test_reading_bank_details_is_separately_held(self):
        assert not who(Role.AP_CLERK).has(Scope.VENDORS_BANK_READ)
        assert who(Role.CONTROLLER).has(Scope.VENDORS_BANK_READ)


class TestRequire:
    def test_require_passes_silently_when_held(self):
        who(Role.CONTROLLER).require(Scope.INVOICES_APPROVE)

    def test_require_raises_403_with_the_missing_scope_named(self):
        with pytest.raises(PermissionDeniedError) as caught:
            who(Role.VIEWER).require(Scope.PAYMENTS_EXECUTE)
        assert caught.value.status_code == 403
        assert "payments:execute" in str(caught.value.details)

    def test_require_checks_every_scope_asked_for(self):
        with pytest.raises(PermissionDeniedError):
            who(Role.AP_CLERK).require(Scope.INVOICES_WRITE, Scope.PAYMENTS_EXECUTE)

    def test_crossing_a_tenant_boundary_raises_its_own_error(self):
        # A distinct type, because this is either a bug or an attack and should
        # never be swallowed by a generic "forbidden" handler.
        with pytest.raises(TenantIsolationError):
            who(Role.OWNER, tenant="ten_1").require_same_tenant("ten_2")

    def test_same_tenant_passes(self):
        who(Role.OWNER, tenant="ten_1").require_same_tenant("ten_1")


class TestExplicitGrants:
    def test_granted_scopes_narrow_a_role_and_never_widen_it(self):
        """``granted_scopes`` intersects the role's scopes, it does not add to them.

        So a key minted against a role can only ever be *less* capable than
        that role. If the list were a union, issuing an API key would become a
        privilege-escalation primitive: any holder of ``apikeys:manage`` could
        mint themselves ``payments:execute``.
        """
        key = Principal(id="usr_1", tenant_id="ten_1", kind="api_key", role=Role.AP_MANAGER,
                        granted_scopes=frozenset({Scope.INVOICES_READ}), is_service=True)
        assert key.has(Scope.INVOICES_READ)
        assert not key.has(Scope.INVOICES_APPROVE), "the grant narrowed the role"
        assert not key.has(Scope.PAYMENTS_EXECUTE)

    def test_a_grant_outside_the_role_confers_nothing(self):
        viewer_key = Principal(id="usr_1", tenant_id="ten_1", kind="api_key", role=Role.VIEWER,
                               granted_scopes=frozenset({Scope.PAYMENTS_EXECUTE}),
                               is_service=True)
        assert not viewer_key.has(Scope.PAYMENTS_EXECUTE)
        assert viewer_key.effective_scopes == frozenset()

    def test_no_grants_means_the_full_role(self):
        assert who(Role.AP_MANAGER).effective_scopes == scopes_for(Role.AP_MANAGER)


class TestSegregationOfDuties:
    def test_the_person_who_entered_the_invoice_cannot_approve_it(self):
        approval = request(forbidden=frozenset({"usr_entry"}))
        allowed, why = approval.can_approve(who(Role.CONTROLLER, actor_id="usr_entry"))
        assert not allowed
        assert "segregation" in why

    def test_approving_your_own_work_raises_a_specific_error(self):
        approval = request(forbidden=frozenset({"usr_entry"}))
        with pytest.raises(SegregationOfDutiesError):
            approval.approve(who(Role.OWNER, actor_id="usr_entry"), NOW)

    def test_even_the_owner_cannot_approve_their_own_invoice(self):
        """Seniority does not dissolve segregation of duties.

        An owner who could approve their own entry would make the control
        decorative, and 'the owner did it' is precisely the case auditors ask
        about.
        """
        approval = request(forbidden=frozenset({"usr_owner"}))
        allowed, _ = approval.can_approve(who(Role.OWNER, actor_id="usr_owner"))
        assert not allowed

    def test_a_colleague_may_approve_it(self):
        approval = request(forbidden=frozenset({"usr_entry"}))
        allowed, why = approval.can_approve(who(Role.AP_MANAGER, actor_id="usr_other"))
        assert allowed, why


class TestApprovalLimits:
    def test_an_amount_within_the_personal_limit_is_allowed(self):
        allowed, why = request(amount="5000.00").can_approve(
            who(Role.AP_MANAGER, limit=usd("20000.00").minor))
        assert allowed, why

    def test_an_amount_above_the_personal_limit_is_refused(self):
        allowed, why = request(amount="50000.00").can_approve(
            who(Role.AP_MANAGER, limit=usd("20000.00").minor))
        assert not allowed
        assert "limit" in why

    def test_the_limit_boundary_is_inclusive(self):
        allowed, _ = request(amount="20000.00").can_approve(
            who(Role.AP_MANAGER, limit=usd("20000.00").minor))
        assert allowed

    def test_no_limit_set_means_the_role_governs(self):
        allowed, _ = request(amount="999999.00").can_approve(who(Role.OWNER, limit=None))
        assert allowed

    def test_a_junior_role_cannot_approve_a_senior_tier(self):
        allowed, why = request(required=Role.CONTROLLER).can_approve(who(Role.AP_CLERK))
        assert not allowed
        assert "controller" in why


class TestApprovalStateMachine:
    def test_an_already_decided_request_cannot_be_decided_again(self):
        # Two approvers clicking at once must not both succeed.
        approval = request(status=ApprovalStatus.APPROVED)
        allowed, why = approval.can_approve(who(Role.OWNER))
        assert not allowed
        assert "approved" in why

    def test_rejecting_a_decided_request_raises(self):
        with pytest.raises(ValidationError):
            request(status=ApprovalStatus.REJECTED).reject(who(Role.OWNER), NOW)

    def test_approving_records_who_when_and_why(self):
        approval = request()
        approval.approve(who(Role.AP_MANAGER, actor_id="usr_appr"), NOW, "checked with the buyer")
        assert approval.status is ApprovalStatus.APPROVED
        assert approval.decided_by == "usr_appr"
        assert approval.decided_at == NOW
        assert approval.actions[-1].note == "checked with the buyer"

    def test_escalation_raises_the_bar_and_reopens_the_request(self):
        approval = request(required=Role.AP_MANAGER)
        approval.escalate(Role.CONTROLLER, NOW)
        assert approval.required_role is Role.CONTROLLER
        assert approval.status is ApprovalStatus.ESCALATED
        allowed, _ = approval.can_approve(who(Role.CONTROLLER, actor_id="usr_ctrl"))
        assert allowed, "an escalated request must still be actionable"

    def test_cancelling_a_decided_request_is_a_no_op(self):
        approval = request(status=ApprovalStatus.APPROVED)
        approval.cancel(NOW)
        assert approval.status is ApprovalStatus.APPROVED

    def test_version_increments_so_concurrent_decisions_collide(self):
        approval = request()
        before = approval.version
        approval.approve(who(Role.AP_MANAGER, actor_id="usr_x"), NOW)
        assert approval.version == before + 1


class TestSystemPrincipals:
    def test_the_system_principal_is_marked_as_a_service(self):
        system = Principal.system()
        assert system.is_service
        assert system.kind == "system"

    def test_an_agent_principal_cannot_exceed_its_delegator(self):
        """The agent acts *as* the user, with their scopes and their limit.

        Giving the agent its own elevated identity would mean a prompt
        injection could do things the person asking could not.
        """
        agent = Principal.agent("ten_1", "usr_1", Role.AP_CLERK,
                                frozenset({Scope.INVOICES_READ}), usd("1000.00").minor)
        assert agent.kind == "agent"
        assert agent.approval_limit_minor == usd("1000.00").minor
        assert not agent.has(Scope.PAYMENTS_EXECUTE)
