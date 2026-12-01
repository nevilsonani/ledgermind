"""Repositories against a real database.

What is tested here is everything a unit test cannot see: that constraints are
actually in the schema, that encryption happens before the bytes hit the disk,
that tenant filters are on every query, and that a transaction aborted by one
constraint violation does not poison its siblings.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text

from ledgermind.core.errors import DuplicateError, NotFoundError, OptimisticConcurrencyError
from ledgermind.core.ids import new_id
from ledgermind.core.money import Money
from ledgermind.domain.approvals.models import ApprovalRequest, ApprovalStatus
from ledgermind.domain.identity.models import Principal, Role, Tenant, User
from ledgermind.domain.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from ledgermind.domain.payments.models import Payment
from ledgermind.domain.vendors.models import BankAccountRef, Vendor, VendorStatus
from ledgermind.infrastructure.crypto.passwords import hash_password

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
BANK_SECRET = "021000021/123456789012"


def usd(amount: str) -> Money:
    return Money.from_major(amount, "USD")


async def make_tenant(container, slug: str = "acme") -> Tenant:
    tenant = Tenant(id=new_id("ten"), name=slug.title(), slug=slug, base_currency="USD")
    async with container.uow_factory() as uow:
        await uow.identity.create_tenant(tenant)
    return tenant


async def make_vendor(container, tenant_id: str, *, name: str = "Northwind Supply",
                      with_bank: bool = True) -> Vendor:
    vendor = Vendor(id=new_id("ven"), tenant_id=tenant_id, name=name,
                    created_at=NOW, updated_at=NOW)
    if with_bank:
        vendor.set_bank(BankAccountRef.build("123456789012", "021000021"),
                        changed_by="usr_seed", now=NOW)
        vendor.verify_bank(verified_by="usr_seed", now=NOW)
        vendor.activate(NOW)
    async with container.uow_factory() as uow:
        await uow.vendors.create(vendor, bank_details=BANK_SECRET if with_bank else None)
    return vendor


def approver(actor_id: str) -> Principal:
    from ledgermind.domain.identity.models import Principal

    return Principal(id=actor_id, tenant_id="ten_1", kind="user", role=Role.CONTROLLER,
                     display_name=actor_id)


def make_invoice(tenant_id: str, vendor_id: str, *, number: str = "INV-1",
                 total: str = "500.00", status: InvoiceStatus = InvoiceStatus.MATCHING,
                 lines: int = 2) -> Invoice:
    return Invoice(
        id=new_id("inv"), tenant_id=tenant_id, vendor_id=vendor_id, status=status,
        invoice_number=number, currency="USD", total=usd(total),
        invoice_date=date(2026, 11, 1), due_date=date(2026, 12, 1),
        content_hash=new_id("hash"),
        lines=[InvoiceLine(line_no=i, description=f"Item {i}", quantity=1,
                           unit_price=usd("10.00"), amount=usd("10.00"))
               for i in range(1, lines + 1)],
    )


class TestEncryptionAtRest:
    async def test_bank_details_are_ciphertext_on_disk(self, container, database):
        """The plaintext must never be readable from the table.

        Checked by querying the column directly rather than through the
        repository, because the repository is the thing that would hide a
        failure to encrypt.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)

        async with database.session() as session:
            stored = (await session.execute(
                text("SELECT encrypted_bank_details FROM vendors WHERE id = :id"),
                {"id": vendor.id},
            )).scalar_one()

        assert stored
        assert BANK_SECRET not in stored
        assert "123456789012" not in stored

    async def test_the_repository_can_still_read_it_back(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        async with container.uow_factory() as uow:
            assert await uow.vendors.decrypt_bank_details(vendor.id, tenant.id) == BANK_SECRET

    async def test_the_read_model_exposes_only_the_last_four_digits(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        async with container.uow_factory() as uow:
            loaded = await uow.vendors.require(vendor.id, tenant.id)
        assert loaded.bank.last4 == "9012"
        assert "123456789012" not in str(loaded.bank)


class TestTenantIsolation:
    async def test_a_record_is_invisible_from_another_tenant(self, container):
        first = await make_tenant(container, "acme")
        second = await make_tenant(container, "globex")
        vendor = await make_vendor(container, first.id)

        async with container.uow_factory() as uow:
            assert await uow.vendors.get(vendor.id, first.id) is not None
            assert await uow.vendors.get(vendor.id, second.id) is None

    async def test_cross_tenant_reads_return_none_not_forbidden(self, container):
        """Returning 404-shaped "not found" rather than 403 is deliberate.

        A different error for "exists but not yours" tells an attacker which
        ids are real, which is a free inventory of another tenant's data.
        """
        first = await make_tenant(container, "acme")
        second = await make_tenant(container, "globex")
        vendor = await make_vendor(container, first.id)
        invoice = make_invoice(first.id, vendor.id)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)

        async with container.uow_factory() as uow:
            assert await uow.invoices.get(invoice.id, second.id) is None
            with pytest.raises(NotFoundError):
                await uow.invoices.require(invoice.id, second.id)

    async def test_list_queries_are_scoped(self, container):
        first = await make_tenant(container, "acme")
        second = await make_tenant(container, "globex")
        vendor_a = await make_vendor(container, first.id, name="Alpha Supply")
        vendor_b = await make_vendor(container, second.id, name="Beta Supply")
        async with container.uow_factory() as uow:
            await uow.invoices.create(make_invoice(first.id, vendor_a.id, number="A-1"))
            await uow.invoices.create(make_invoice(second.id, vendor_b.id, number="B-1"))

        async with container.uow_factory() as uow:
            mine = await uow.invoices.list(first.id, limit=50)
        assert [i.invoice_number for i in mine] == ["A-1"]


class TestInvoiceConstraints:
    async def test_the_database_rejects_a_duplicate_invoice_number(self, container):
        """Belt and braces with the risk engine.

        The risk engine catches duplicates with context; this index catches
        them even when a bug, a race, or a direct SQL import bypasses the
        application path entirely.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        async with container.uow_factory() as uow:
            await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-77"))

        with pytest.raises(DuplicateError) as caught:
            async with container.uow_factory() as uow:
                await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-77"))
        assert caught.value.details["invoice_number"] == "INV-77"

    async def test_the_same_number_is_allowed_for_a_different_vendor(self, container):
        tenant = await make_tenant(container)
        first = await make_vendor(container, tenant.id, name="Alpha Supply")
        second = await make_vendor(container, tenant.id, name="Beta Supply")
        async with container.uow_factory() as uow:
            await uow.invoices.create(make_invoice(tenant.id, first.id, number="INV-1"))
            await uow.invoices.create(make_invoice(tenant.id, second.id, number="INV-1"))

    async def test_a_number_can_be_reused_after_a_rejection(self, container):
        """The uniqueness index is partial: it covers only *live* invoices.

        A vendor who corrects and resubmits a rejected invoice keeps the same
        number, and a full unique index would block that forever.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        rejected = make_invoice(tenant.id, vendor.id, number="INV-9",
                                status=InvoiceStatus.MATCHING)
        async with container.uow_factory() as uow:
            await uow.invoices.create(rejected)
            rejected.transition(InvoiceStatus.REJECTED, now=NOW, reason="wrong amount")
            await uow.invoices.save(rejected)

        async with container.uow_factory() as uow:
            await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-9"))

    async def test_lines_survive_a_resave(self, container):
        """Re-saving must update lines in place.

        Clearing and re-appending looks equivalent but is not: SQLAlchemy
        orders INSERTs before DELETEs inside a flush, so the recreated
        line_no 1 collides with the one still in the table.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id, lines=2)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)

        for attempt in range(3):
            async with container.uow_factory() as uow:
                loaded = await uow.invoices.require(invoice.id, tenant.id)
                loaded.lines[0].description = f"updated {attempt}"
                await uow.invoices.save(loaded)

        async with container.uow_factory() as uow:
            final = await uow.invoices.require(invoice.id, tenant.id)
        assert len(final.lines) == 2
        assert final.lines[0].description == "updated 2"

    async def test_adding_and_removing_lines_is_reflected(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id, lines=3)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)

        async with container.uow_factory() as uow:
            loaded = await uow.invoices.require(invoice.id, tenant.id)
            loaded.lines = loaded.lines[:1] + [
                InvoiceLine(line_no=2, description="replacement", quantity=2,
                            unit_price=usd("5.00"), amount=usd("10.00"))]
            await uow.invoices.save(loaded)

        async with container.uow_factory() as uow:
            final = await uow.invoices.require(invoice.id, tenant.id)
        assert [line.line_no for line in final.lines] == [1, 2]
        assert final.lines[1].description == "replacement"

    async def test_money_survives_the_round_trip_exactly(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id, total="1234567.89")
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)
        async with container.uow_factory() as uow:
            loaded = await uow.invoices.require(invoice.id, tenant.id)
        assert loaded.total.minor == 123_456_789
        assert loaded.total.currency == "USD"

    async def test_content_hash_lookup_finds_an_exact_resubmission(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)
        async with container.uow_factory() as uow:
            found = await uow.invoices.find_by_content_hash(tenant.id, invoice.content_hash)
        assert found is not None and found.id == invoice.id


class TestTransactionIsolation:
    async def test_a_constraint_violation_does_not_poison_the_unit_of_work(self, container):
        """The duplicate insert runs inside a SAVEPOINT.

        Without one, the failed INSERT aborts the whole transaction and every
        later statement raises PendingRollbackError -- so one duplicate in a
        batch would lose the entire batch.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        async with container.uow_factory() as uow:
            await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-A"))

        async with container.uow_factory() as uow:
            with pytest.raises(DuplicateError):
                await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-A"))
            # The same transaction must still be usable.
            await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-B"))
            await uow.audit.record(tenant_id=tenant.id, actor_id="usr_1", actor_kind="user",
                                   action="invoice.ingest", resource_type="invoice",
                                   resource_id="inv_x")

        async with container.uow_factory() as uow:
            numbers = {i.invoice_number for i in await uow.invoices.list(tenant.id, limit=50)}
        assert numbers == {"INV-A", "INV-B"}

    async def test_an_exception_rolls_the_whole_unit_of_work_back(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)

        with pytest.raises(RuntimeError):
            async with container.uow_factory() as uow:
                await uow.invoices.create(make_invoice(tenant.id, vendor.id, number="INV-ROLL"))
                raise RuntimeError("something failed downstream")

        async with container.uow_factory() as uow:
            assert await uow.invoices.list(tenant.id, limit=50) == []


class TestOptimisticConcurrency:
    async def test_a_stale_version_is_rejected(self, container):
        """Two approvers deciding at once: exactly one wins."""
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id)
        approval = ApprovalRequest(id=new_id("apr"), tenant_id=tenant.id, invoice_id=invoice.id,
                                   amount=usd("5000.00"), required_role=Role.AP_MANAGER,
                                   reason="above ceiling")
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)
            await uow.approvals.create(approval)

        async with container.uow_factory() as uow:
            first = await uow.approvals.require(approval.id, tenant.id)
        async with container.uow_factory() as uow:
            second = await uow.approvals.require(approval.id, tenant.id)

        stale_version = second.version
        async with container.uow_factory() as uow:
            first.approve(approver("usr_first"), NOW, "first in wins")
            await uow.approvals.save(first, expected_version=first.version - 1)

        with pytest.raises(OptimisticConcurrencyError):
            async with container.uow_factory() as uow:
                second.reject(approver("usr_second"), NOW, "too late")
                await uow.approvals.save(second, expected_version=stale_version)

        async with container.uow_factory() as uow:
            final = await uow.approvals.require(approval.id, tenant.id)
        assert final.status is ApprovalStatus.APPROVED
        assert final.decided_by == "usr_first"

    async def test_the_version_advances_even_if_the_caller_forgets_to_bump(self, container):
        """The guard must not depend on the caller using a bumping method.

        A caller that sets a field directly would otherwise leave the stored
        version untouched, silently disabling the check for every other holder
        of that row -- the exact situation the guard exists to prevent.
        """
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)

        async with container.uow_factory() as uow:
            loaded = await uow.invoices.require(invoice.id, tenant.id)
            before = loaded.version
            loaded.decision_reason = "set directly, bypassing transition()"
            await uow.invoices.save(loaded, expected_version=before)

        async with container.uow_factory() as uow:
            reloaded = await uow.invoices.require(invoice.id, tenant.id)
        assert reloaded.version == before + 1
        with pytest.raises(OptimisticConcurrencyError):
            async with container.uow_factory() as uow:
                await uow.invoices.save(reloaded, expected_version=before)


class TestIdempotency:
    async def test_the_same_payment_key_is_accepted_once(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        invoice = make_invoice(tenant.id, vendor.id, status=InvoiceStatus.APPROVED)
        async with container.uow_factory() as uow:
            await uow.invoices.create(invoice)

        def payment() -> Payment:
            return Payment(id=new_id("pay"), tenant_id=tenant.id, invoice_id=invoice.id,
                           vendor_id=vendor.id, amount=usd("500.00"),
                           scheduled_date=date(2026, 12, 1),
                           idempotency_key="pay-once-please")

        async with container.uow_factory() as uow:
            assert await uow.payments.create(payment()) is not None
        async with container.uow_factory() as uow:
            assert await uow.payments.create(payment()) is None, "the second insert must be refused"

        async with container.uow_factory() as uow:
            assert len(await uow.payments.for_invoice(invoice.id, tenant.id)) == 1

    async def test_inbound_events_are_claimed_exactly_once(self, container):
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            assert await uow.inbound.claim(tenant.id, "email_intake", "evt-1") is True
        async with container.uow_factory() as uow:
            assert await uow.inbound.claim(tenant.id, "email_intake", "evt-1") is False

    async def test_a_claim_result_can_be_attached_and_resolved(self, container):
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            await uow.inbound.claim(tenant.id, "slack", "evt-2")
            await uow.inbound.attach_result(tenant.id, "slack", "evt-2", "inv_abc")
        async with container.uow_factory() as uow:
            assert await uow.inbound.resolve(tenant.id, "slack", "evt-2") == "inv_abc"

    async def test_the_same_event_id_from_different_sources_is_distinct(self, container):
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            assert await uow.inbound.claim(tenant.id, "slack", "shared-id") is True
            assert await uow.inbound.claim(tenant.id, "email_intake", "shared-id") is True


class TestAuditTrail:
    async def test_events_are_recorded_with_the_correlation_id(self, container):
        from ledgermind.core.context import bind_context

        tenant = await make_tenant(container)
        with bind_context(correlation_id="corr_known", tenant_id=tenant.id):
            async with container.uow_factory() as uow:
                await uow.audit.record(tenant_id=tenant.id, actor_id="usr_1", actor_kind="user",
                                       action="invoice.approve", resource_type="invoice",
                                       resource_id="inv_1", summary="approved")

        async with container.uow_factory() as uow:
            events = await uow.audit.list(tenant.id)
        assert events[0]["correlation_id"] == "corr_known"
        assert events[0]["action"] == "invoice.approve"

    async def test_secrets_in_the_detail_payload_are_scrubbed_before_storage(self, container):
        """Redaction happens on write, not on read.

        Filtering at read time means the secret is still in the table, where a
        backup, a replica or a direct query will find it.
        """
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            await uow.audit.record(tenant_id=tenant.id, actor_id="usr_1", actor_kind="user",
                                   action="vendor.update_bank", resource_type="vendor",
                                   resource_id="ven_1",
                                   detail={"account_number": "123456789012", "note": "ok"})

        async with container.uow_factory() as uow:
            event = (await uow.audit.list(tenant.id))[0]
        assert "123456789012" not in str(event["detail"])
        assert event["detail"]["note"] == "ok"

    async def test_the_log_can_be_filtered_by_action_and_resource(self, container):
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            for action, resource in (("invoice.approve", "inv_1"), ("invoice.reject", "inv_2"),
                                     ("invoice.approve", "inv_3")):
                await uow.audit.record(tenant_id=tenant.id, actor_id="usr_1", actor_kind="user",
                                       action=action, resource_type="invoice",
                                       resource_id=resource)

        async with container.uow_factory() as uow:
            approvals = await uow.audit.list(tenant.id, action="invoice.approve")
            single = await uow.audit.list(tenant.id, resource_id="inv_2")
        assert len(approvals) == 2
        assert len(single) == 1


class TestUserRepository:
    async def test_email_lookup_is_case_insensitive(self, container):
        tenant = await make_tenant(container)
        user = User(id=new_id("usr"), tenant_id=tenant.id, email="Dana.Controller@Acme.Example",
                    password_hash=hash_password("Gl4cier-Rhythm-Vault-2026", rounds=4),
                    role=Role.CONTROLLER)
        async with container.uow_factory() as uow:
            await uow.identity.create_user(user)
        async with container.uow_factory() as uow:
            found = await uow.identity.get_user_by_email("dana.controller@acme.example")
        assert found is not None and found.id == user.id

    async def test_candidate_approvers_are_filtered_by_rank(self, container):
        tenant = await make_tenant(container)
        async with container.uow_factory() as uow:
            for email, role in (("clerk@a.example", Role.AP_CLERK),
                                ("mgr@a.example", Role.AP_MANAGER),
                                ("ctrl@a.example", Role.CONTROLLER)):
                await uow.identity.create_user(User(
                    id=new_id("usr"), tenant_id=tenant.id, email=email,
                    password_hash=hash_password("Gl4cier-Rhythm-Vault-2026", rounds=4),
                    role=role))

        async with container.uow_factory() as uow:
            senior = await uow.identity.users_with_role_at_least(tenant.id, Role.AP_MANAGER.rank)
        assert {u.email for u in senior} == {"mgr@a.example", "ctrl@a.example"}


class TestVendorRepository:
    async def test_near_duplicate_names_are_detectable(self, container):
        # Duplicate vendor records split spend and let the same invoice be
        # paid twice under two supplier ids.
        tenant = await make_tenant(container)
        await make_vendor(container, tenant.id, name="Northwind Industrial Supply Co.")
        async with container.uow_factory() as uow:
            from ledgermind.domain.vendors.models import normalize_vendor_name

            hit = await uow.vendors.find_by_normalized_name(
                tenant.id, normalize_vendor_name("northwind industrial supply company"))
        assert hit is not None

    async def test_changing_bank_details_puts_the_vendor_on_hold(self, container):
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        assert vendor.payable

        async with container.uow_factory() as uow:
            loaded = await uow.vendors.require(vendor.id, tenant.id)
            changed = loaded.set_bank(BankAccountRef.build("999988887777", "121000358"),
                                      changed_by="usr_attacker", now=NOW)
            assert changed
            await uow.vendors.save(loaded, bank_details="121000358/999988887777",
                                   update_bank=True)

        async with container.uow_factory() as uow:
            final = await uow.vendors.require(vendor.id, tenant.id)
        assert final.status is VendorStatus.ON_HOLD
        assert not final.payable
        assert final.bank.last4 == "7777"
        # Exactly one event: the *change*. First-time entry during onboarding
        # is deliberately not recorded as a change event, because treating
        # every new vendor as a fraud signal would make the signal worthless.
        assert len(final.bank_change_history) == 1
        assert final.bank_change_history[0].old_last4 == "9012"
        assert final.bank_change_history[0].new_last4 == "7777"
        assert not final.bank_change_history[0].verified

    async def test_resubmitting_the_same_bank_details_is_not_a_change(self, container):
        # An idempotent update must not punish the vendor with a hold.
        tenant = await make_tenant(container)
        vendor = await make_vendor(container, tenant.id)
        async with container.uow_factory() as uow:
            loaded = await uow.vendors.require(vendor.id, tenant.id)
            assert loaded.set_bank(BankAccountRef.build("123456789012", "021000021"),
                                   changed_by="usr_1", now=NOW) is False
            assert loaded.payable
