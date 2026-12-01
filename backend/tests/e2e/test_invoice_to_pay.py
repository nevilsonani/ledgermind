"""End-to-end business workflows, driven entirely through the HTTP API.

These are the journeys the product is sold on. Each one starts from an invoice
document and ends at a terminal state, touching extraction, matching, policy,
risk, approval, payment and the audit trail -- the same way a customer would.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


def document(*, vendor: str, number: str, po: str | None, lines, total: str,
             invoice_date: str = "2026-01-20") -> str:
    rows = "\n".join(f"{desc:<36}{qty:>5}      {unit:>9}    {amount:>11}"
                     for desc, qty, unit, amount in lines)
    po_line = f"Purchase Order #: {po}\n" if po else ""
    return (
        f"Remit To: {vendor}\n\nINVOICE\n\n"
        f"Invoice Number: {number}\n"
        f"Invoice Date: {invoice_date}\n"
        f"{po_line}Terms: Net 30\n\n"
        "Bill To: Acme Corp, Accounts Payable\n\n"
        "Description                           Qty      Unit Price        Amount\n"
        f"{rows}\n\n"
        f"                                            Total Due:       ${total}\n"
    )


async def provision(client, headers, *, vendor_name: str, po_number: str, sku: str,
                    description: str, quantity: float, unit_price: str,
                    receive: float | None = None, requires_receipt: bool = True) -> dict:
    """Set up the procurement side the way a customer would: vendor, PO, receipt.

    Built fresh per test rather than leaning on seeded ids, so a change to the
    demo data cannot quietly turn an end-to-end assertion into a tautology.
    """
    vendor = (await client.post("/api/v1/vendors", headers=headers, json={
        "name": vendor_name, "payment_terms_days": 30, "default_gl_code": "6000",
        "account_number": "123456789012", "routing_number": "021000021"})).json()
    assert vendor.get("payable") is True, vendor

    po = (await client.post("/api/v1/purchase-orders", headers=headers, json={
        "po_number": po_number, "vendor_id": vendor["id"],
        "requires_receipt": requires_receipt,
        "lines": [{"description": description, "sku": sku,
                   "quantity": quantity, "unit_price": unit_price}]})).json()
    assert po.get("po_number") == po_number, po

    receipt = None
    if requires_receipt:
        delivered = quantity if receive is None else receive
        receipt = (await client.post(f"/api/v1/purchase-orders/{po['id']}/receipts",
                                     headers=headers,
                                     json={"receipt_number": f"GR-{po_number}",
                                           "lines": [{"po_line_no": 1,
                                                      "quantity_received": delivered}]})).json()
        assert receipt.get("id"), receipt

    return {"vendor": vendor, "po": po, "receipt": receipt}


async def drain(client, headers) -> dict:
    """Run the queue to quiescence the way a worker process would."""
    totals = {"claimed": 0, "succeeded": 0, "failed": 0}
    for _ in range(10):
        report = (await client.post("/api/v1/jobs/tick?batch=50", headers=headers)).json()
        for key in totals:
            totals[key] += report[key]
        if not report["did_work"]:
            break
    return totals


class TestTouchlessPath:
    async def test_a_small_clean_invoice_is_approved_without_a_human(self, client, auth,
                                                                     workspace):
        """The product's core claim, measured end to end.

        A small invoice from an approved vendor, matching its PO and receipt,
        with confident extraction, must clear without anyone touching it --
        and must still leave a complete, attributable audit trail.
        """
        setup = await provision(client, auth["controller"],
                                vendor_name="Clearwater Fixings Ltd", po_number="PO-E2E-1",
                                sku="CW-BOLT-M6", description="Stainless bolts M6",
                                quantity=100, unit_price="2.10")
        assert setup["po"]["status"] == "open"

        payload = document(vendor="Clearwater Fixings Ltd", number="E2E-CLEAN-1",
                           po="PO-E2E-1",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()

        assert created["decision"]["outcome"] == "auto_approved"
        assert created["invoice"]["status"] == "approved"
        # The automated approver is named rather than left blank: "approved by
        # nobody" is indistinguishable from a missing record, and an auditor
        # needs to see that the system took this decision, not a person.
        assert created["invoice"]["approved_by"] == ["system:auto"]

        reasons = " ".join(created["decision"]["reasons"]).lower()
        assert "ceiling" in reasons
        assert "match" in reasons

        audit = (await client.get(
            f"/api/v1/audit?resource_id={created['invoice']['id']}",
            headers=auth["controller"])).json()
        actions = [event["action"] for event in audit["items"]]
        assert "invoice.ingest" in actions
        assert "invoice.auto_approved" in actions

    async def test_the_touchless_invoice_can_then_be_paid_and_settles(self, client, auth,
                                                                       workspace):
        await provision(client, auth["controller"], vendor_name="Clearwater Fixings Ltd",
                        po_number="PO-E2E-2", sku="CW-BOLT-M6",
                        description="Stainless bolts M6", quantity=100, unit_price="2.10")
        payload = document(vendor="Clearwater Fixings Ltd", number="E2E-CLEAN-2",
                           po="PO-E2E-2",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()
        assert created["invoice"]["status"] == "approved", created["decision"]
        invoice_id = created["invoice"]["id"]

        scheduled = (await client.post("/api/v1/payments", headers=auth["approver"],
                                       json={"invoice_id": invoice_id})).json()
        assert scheduled["created"] is True
        assert scheduled["payment"]["amount"]["minor"] == 21_000

        await drain(client, auth["controller"])

        final = (await client.get(f"/api/v1/invoices/{invoice_id}",
                                  headers=auth["controller"])).json()
        assert final["status"] == "paid"
        assert final["paid_at"]

        payments = (await client.get("/api/v1/payments", headers=auth["approver"])).json()
        mine = next(p for p in payments["items"] if p["invoice_id"] == invoice_id)
        assert mine["status"] == "settled"
        assert mine["external_reference"], "a settled payment needs a reconcilable reference"


class TestExceptionPath:
    async def test_price_creep_is_caught_routed_overridden_and_paid(self, client, auth,
                                                                     workspace):
        """The full exception lifecycle, which is where the product earns trust.

        A vendor bills above the agreed PO price. The match engine catches it,
        the invoice lands in the exception queue with the offending line named,
        an authorised approver overrides it with their eyes open, and the
        override is audited under its own action -- distinguishable forever
        from a routine approval.
        """
        await provision(client, auth["controller"], vendor_name="Clearwater Fixings Ltd",
                        po_number="PO-E2E-3", sku="CW-SHELF",
                        description="Steel shelving unit", quantity=6, unit_price="210.00")
        payload = document(vendor="Clearwater Fixings Ltd", number="E2E-CREEP-1",
                           po="PO-E2E-3",
                           lines=[("Steel shelving unit", 6, "260.00", "1560.00")],
                           total="1560.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()
        invoice_id = created["invoice"]["id"]

        assert created["invoice"]["status"] == "exception"
        assert "price_over_tolerance" in created["decision"]["match_summary"]["exceptions"]

        detail = (await client.get(f"/api/v1/invoices/{invoice_id}",
                                   headers=auth["controller"])).json()
        offending = [line for line in detail["match_summary"]["lines"]
                     if line["status"] == "exception"]
        assert offending, "the approver must be told which line is wrong"

        queue = (await client.get("/api/v1/invoices/exceptions",
                                  headers=auth["controller"])).json()
        assert any(item["id"] == invoice_id for item in queue["items"])

        approvals = (await client.get("/api/v1/approvals?limit=100",
                                      headers=auth["controller"])).json()["items"]
        approval = next(a for a in approvals if a["invoice_id"] == invoice_id)

        decided = await client.post(f"/api/v1/approvals/{approval['id']}/decide",
                                    headers=auth["controller"],
                                    json={"approve": True,
                                          "note": "price rise agreed with procurement"})
        assert decided.status_code == 200

        after = (await client.get(f"/api/v1/invoices/{invoice_id}",
                                  headers=auth["controller"])).json()
        assert after["status"] == "approved"

        audit = (await client.get(f"/api/v1/audit?resource_id={invoice_id}",
                                  headers=auth["controller"])).json()
        actions = [event["action"] for event in audit["items"]]
        assert "invoice.override_approve" in actions, \
            "an override must never be recorded as an ordinary approval"

    async def test_a_missing_po_is_held_not_silently_paid(self, client, auth, workspace):
        payload = document(vendor="Fabrikam Cloud Services", number="E2E-NOPO-1",
                           po=None,
                           lines=[("Emergency courier", 1, "6200.00", "6200.00")],
                           total="6200.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()
        assert created["invoice"]["status"] in ("exception", "needs_review")
        assert created["invoice"]["status"] != "approved"

    async def test_a_duplicate_submission_is_rejected_with_the_original_named(self, client,
                                                                              auth, workspace):
        """Duplicate payment is the largest recoverable loss in AP.

        The same invoice number from the same vendor is rejected outright
        rather than queued, and the rejection names the original so a human
        can confirm the call in seconds.
        """
        await provision(client, auth["controller"], vendor_name="Clearwater Fixings Ltd",
                        po_number="PO-E2E-4", sku="CW-BOLT-M6",
                        description="Stainless bolts M6", quantity=200, unit_price="2.10")
        payload = document(vendor="Clearwater Fixings Ltd", number="E2E-DUP-1",
                           po="PO-E2E-4",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00")
        first = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                   json={"document_text": payload})).json()
        assert first["created"] is True

        # The same invoice re-sent under a different date: a new document, so
        # the content hash differs and only the business-level check -- same
        # vendor, same invoice number -- can catch it.
        retyped = document(vendor="Clearwater Fixings Ltd", number="E2E-DUP-1",
                           po="PO-E2E-4",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00", invoice_date="2026-02-02")
        second = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                    json={"document_text": retyped})).json()

        assert second["created"] is True, "a different document, so a new record"
        assert second["invoice"]["status"] == "rejected"
        assert "exact_duplicate" in second["invoice"]["risk_flags"]
        assert first["invoice"]["id"] in str(second["decision"]) or \
            second["invoice"]["rejected_reason"]

    async def test_an_illegible_document_goes_to_a_human_not_to_a_guess(self, client, auth,
                                                                        workspace):
        """Low confidence must route to review, never produce a confident guess.

        A fabricated total that happens to fall under the auto-approve ceiling
        would be paid without anyone reading the document.
        """
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"], json={
            "document_text": "scan failed\n~~~~~~~~\n[unreadable]\nplease resubmit\n"})).json()

        assert created["invoice"]["status"] == "needs_review"
        assert created["invoice"]["total"] is None or created["invoice"]["total"]["minor"] == 0
        assert created["decision"]["extraction_confidence"] < 0.8

    async def test_a_human_keys_the_illegible_invoice_and_it_proceeds(self, client, auth,
                                                                      workspace):
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"], json={
            "document_text": "scan failed badly\n~~~~~~~~\n[unreadable]\n"})).json()
        invoice_id = created["invoice"]["id"]

        vendors = (await client.get("/api/v1/vendors", headers=auth["controller"])).json()["items"]
        vendor = next(v for v in vendors if v["payable"])

        corrected = (await client.patch(f"/api/v1/invoices/{invoice_id}",
                                        headers=auth["clerk"],
                                        json={"invoice_number": "E2E-KEYED-1",
                                              "vendor_id": vendor["id"],
                                              "total_major": "180.00",
                                              "gl_code": "6000",
                                              "reprocess": True})).json()

        assert corrected["invoice"]["invoice_number"] == "E2E-KEYED-1"
        assert corrected["invoice"]["status"] != "needs_review"
        assert corrected["decision"] is not None

        detail = (await client.get(f"/api/v1/invoices/{invoice_id}",
                                   headers=auth["controller"])).json()
        human = [f for f in detail["extraction"]["fields"] if f["source"] == "human"]
        assert human, "a corrected field must be attributed to the human who keyed it"
        assert all(f["confidence"] == 1.0 for f in human)


class TestFraudPath:
    async def test_a_bank_change_freezes_payment_until_two_people_agree(self, client, auth,
                                                                        workspace):
        """Vendor bank-change fraud, blocked end to end.

        The attacker's goal is a legitimate invoice paid to a new account. The
        change puts the vendor on hold, a second principal must verify it, and
        in the meantime the payment endpoint refuses -- so the fraud needs two
        compromised accounts, not one.
        """
        setup = await provision(client, auth["controller"],
                                vendor_name="Clearwater Fixings Ltd", po_number="PO-E2E-5",
                                sku="CW-BOLT-M6", description="Stainless bolts M6",
                                quantity=100, unit_price="2.10")
        vendor = setup["vendor"]

        payload = document(vendor=vendor["name"], number="E2E-FRAUD-1", po="PO-E2E-5",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()
        assert created["invoice"]["status"] == "approved", created["decision"]
        invoice_id = created["invoice"]["id"]

        changed = await client.put(f"/api/v1/vendors/{vendor['id']}/bank",
                                   headers=auth["clerk"],
                                   json={"account_number": "999988887777",
                                         "routing_number": "121000358"})
        assert changed.status_code == 200
        assert changed.json()["payable"] is False

        blocked = await client.post("/api/v1/payments", headers=auth["approver"],
                                    json={"invoice_id": invoice_id})
        assert blocked.status_code == 422
        assert "on_hold" in str(blocked.json()["error"]["details"])

        verified = await client.post(f"/api/v1/vendors/{vendor['id']}/bank/verify",
                                     headers=auth["controller"])
        assert verified.status_code == 200
        assert verified.json()["payable"] is True

        released = await client.post("/api/v1/payments", headers=auth["approver"],
                                     json={"invoice_id": invoice_id})
        assert released.status_code == 201

    async def test_an_invoice_arriving_during_a_bank_hold_is_flagged(self, client, auth,
                                                                      workspace):
        setup = await provision(client, auth["controller"],
                                vendor_name="Clearwater Fixings Ltd", po_number="PO-E2E-6",
                                sku="CW-BOLT-M6", description="Stainless bolts M6",
                                quantity=100, unit_price="2.10")
        vendor = setup["vendor"]
        await client.put(f"/api/v1/vendors/{vendor['id']}/bank", headers=auth["clerk"],
                         json={"account_number": "777766665555",
                               "routing_number": "121000358"})

        payload = document(vendor=vendor["name"], number="E2E-FRAUD-2", po="PO-E2E-6",
                           lines=[("Stainless bolts M6", 100, "2.10", "210.00")],
                           total="210.00")
        created = (await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": payload})).json()

        assert created["invoice"]["status"] != "approved"
        assert "vendor_bank_changed" in created["invoice"]["risk_flags"]


class TestAgentWorkflow:
    async def test_the_copilot_can_drive_the_whole_approval_with_a_human_in_the_loop(
            self, client, auth, workspace):
        """Natural language in, audited action out -- with a confirmation gate.

        The agent summarises, proposes, and only acts once a person confirms;
        and the resulting audit entry names the human, not the agent.
        """
        summary = (await client.post("/api/v1/agent/ask", headers=auth["controller"],
                                     json={"prompt": "what is waiting on me?"})).json()
        assert summary["answer"]
        assert summary["requires_confirmation"] is False

        exceptions = (await client.post("/api/v1/agent/ask", headers=auth["controller"],
                                        json={"prompt": "show me the exceptions"})).json()
        assert exceptions["answer"]

        pending = (await client.get("/api/v1/approvals", headers=auth["approver"])).json()["items"]
        target = pending[0]

        proposal = (await client.post("/api/v1/agent/ask", headers=auth["approver"],
                                      json={"prompt": f"approve {target['id']}"})).json()
        assert proposal["requires_confirmation"] is True
        assert proposal["proposed_action"]["action"]

        confirmed = (await client.post(
            "/api/v1/agent/ask", headers=auth["approver"],
            json={"prompt": "yes, go ahead",
                  "confirm_token": proposal["proposed_action"]["confirm_token"]})).json()
        assert "approved" in confirmed["answer"]

        audit = (await client.get(f"/api/v1/audit?resource_id={target['invoice_id']}",
                                  headers=auth["controller"])).json()
        approval_events = [e for e in audit["items"] if "approve" in e["action"]]
        assert approval_events
        assert approval_events[0]["actor_id"].startswith("usr_"), \
            "the human, not the agent, is the responsible actor"


class TestWorkspaceLifecycle:
    async def test_a_brand_new_workspace_can_be_taken_to_a_paid_invoice(self, client):
        """The whole product from zero: register, onboard, ingest, pay.

        Starting from an empty workspace proves there is no dependency on
        seeded data anywhere in the flow.
        """
        registered = (await client.post("/api/v1/auth/register", json={
            "company_name": "Initech LLC", "slug": "initech",
            "email": "owner@initech.example", "password": "Qu4rtz-Harbour-Lantern-2026",
            "display_name": "Initech Owner"})).json()
        owner = {"Authorization": f"Bearer {registered['access_token']}"}

        vendor = (await client.post("/api/v1/vendors", headers=owner, json={
            "name": "Initrode Supplies", "email": "ap@initrode.example",
            "payment_terms_days": 30, "default_gl_code": "6000",
            "account_number": "123456789012", "routing_number": "021000021"})).json()
        assert vendor["payable"] is True

        payload = document(vendor="Initrode Supplies", number="INIT-0001", po=None,
                           lines=[("Office chairs", 2, "95.00", "190.00")],
                           total="190.00")
        created = (await client.post("/api/v1/invoices", headers=owner,
                                     json={"document_text": payload})).json()
        assert created["created"] is True
        invoice_id = created["invoice"]["id"]

        status = created["invoice"]["status"]
        if status != "approved":
            approvals = (await client.get("/api/v1/approvals?limit=50",
                                          headers=owner)).json()["items"]
            mine = [a for a in approvals if a["invoice_id"] == invoice_id]
            if mine:
                # The owner keyed it, so segregation of duties bars them from
                # approving it: a second person is required, exactly as designed.
                assert mine[0]["can_i_approve"] is False
                invited = await client.post("/api/v1/auth/users", headers=owner, json={
                    "email": "controller@initech.example",
                    "password": "Qu4rtz-Harbour-Lantern-2026", "role": "controller",
                    "display_name": "Initech Controller"})
                assert invited.status_code == 201
                session = (await client.post("/api/v1/auth/login", json={
                    "email": "controller@initech.example",
                    "password": "Qu4rtz-Harbour-Lantern-2026"})).json()
                second = {"Authorization": f"Bearer {session['access_token']}"}

                decided = await client.post(f"/api/v1/approvals/{mine[0]['id']}/decide",
                                            headers=second,
                                            json={"approve": True, "note": "checked"})
                assert decided.status_code == 200

        paid = await client.post("/api/v1/payments", headers=owner,
                                 json={"invoice_id": invoice_id})
        assert paid.status_code == 201

        await drain(client, owner)
        final = (await client.get(f"/api/v1/invoices/{invoice_id}", headers=owner)).json()
        assert final["status"] == "paid"

        dashboard = (await client.get("/api/v1/dashboard", headers=owner)).json()
        assert dashboard["invoice_counts"].get("paid") == 1
