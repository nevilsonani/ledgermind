"""Performance characterisation.

These are not benchmarks of the hardware; they are guards against the kinds of
regression that are invisible in a functional test and fatal in production: a
quadratic duplicate scan, an N+1 query behind a list endpoint, or a decision
path that quietly starts calling out to a model.

The thresholds are deliberately loose. A tight bound on a developer laptop or
a shared CI runner is a flaky test, and a flaky performance test gets muted,
which is worse than not having one.
"""

from __future__ import annotations

import asyncio
import time

import pytest

pytestmark = pytest.mark.performance


def document(number: str, *, total: str = "210.00", vendor: str = "Clearwater Fixings Ltd",
             po: str | None = "PO-PERF-1") -> str:
    po_line = f"Purchase Order #: {po}\n" if po else ""
    return (
        f"Remit To: {vendor}\n\nINVOICE\n\n"
        f"Invoice Number: {number}\n"
        "Invoice Date: 2026-01-20\n"
        f"{po_line}Terms: Net 30\n\n"
        "Bill To: Acme Corp, Accounts Payable\n\n"
        "Description                           Qty      Unit Price        Amount\n"
        f"Stainless bolts M6                      100          2.10          {total}\n\n"
        f"                                            Total Due:       ${total}\n"
    )


class TestExtractionThroughput:
    def test_rule_based_extraction_is_fast_enough_to_run_inline(self):
        """Extraction runs synchronously on the ingest request path.

        If it were slow, ingest would have to become fire-and-forget and the
        caller would lose the decision in the response -- which is the main
        thing the API offers.
        """
        from ledgermind.application.extraction.deterministic import extract_invoice_text

        payloads = [document(f"PERF-{index}") for index in range(200)]
        started = time.perf_counter()
        for payload in payloads:
            extract_invoice_text(payload)
        elapsed = time.perf_counter() - started

        per_document_ms = (elapsed / len(payloads)) * 1000
        assert per_document_ms < 25, f"{per_document_ms:.2f}ms per document is too slow for inline use"

    def test_extraction_cost_is_linear_in_document_size(self):
        # A superlinear regex would turn a long multi-page invoice into a
        # request timeout, and documents are attacker-influenced input.
        from ledgermind.application.extraction.deterministic import extract_invoice_text

        small = document("PERF-SMALL")
        large = small + ("Additional detail line that carries no fields.\n" * 400)

        def measure(text: str) -> float:
            started = time.perf_counter()
            for _ in range(20):
                extract_invoice_text(text)
            return time.perf_counter() - started

        small_time = measure(small)
        large_time = measure(large)
        growth = large_time / max(small_time, 1e-6)
        size_growth = len(large) / len(small)

        assert growth < size_growth * 4, (
            f"time grew {growth:.1f}x for a {size_growth:.1f}x larger document")


class TestDecisionThroughput:
    def test_the_pure_decision_path_is_microseconds(self):
        """Match, policy and risk are pure functions over in-memory data.

        Keeping them free of IO is what lets the whole decision run inline;
        this test fails loudly if someone adds a database call to one.
        """
        from decimal import Decimal

        from ledgermind.core.money import Money
        from ledgermind.domain.invoices.models import Invoice, InvoiceLine
        from ledgermind.domain.matching.engine import MatchTolerance, match_invoice
        from ledgermind.domain.procurement.models import (
            GoodsReceipt,
            GoodsReceiptLine,
            PurchaseOrder,
            PurchaseOrderLine,
        )

        def usd(amount: str) -> Money:
            return Money.from_major(amount, "USD")

        po = PurchaseOrder(
            id="po_1", tenant_id="ten_1", po_number="PO-1", vendor_id="ven_1", currency="USD",
            lines=[PurchaseOrderLine(index, f"Item {index}", f"SKU-{index}", 10, usd("12.00"))
                   for index in range(1, 21)])
        receipt = GoodsReceipt(
            id="gr_1", tenant_id="ten_1", receipt_number="GR-1", po_id="po_1",
            lines=[GoodsReceiptLine(index, 10, __import__("datetime").date(2026, 1, 10))
                   for index in range(1, 21)])
        invoice = Invoice(
            id="inv_1", tenant_id="ten_1", vendor_id="ven_1", invoice_number="INV-1",
            po_number="PO-1", currency="USD", total=usd("2400.00"),
            lines=[InvoiceLine(index, f"Item {index}", 10, usd("12.00"), usd("120.00"),
                               po_line_no=index)
                   for index in range(1, 21)])
        tolerance = MatchTolerance(price_pct=Decimal("2.0"), quantity_pct=Decimal("0"),
                                   amount_abs=usd("1.00"))

        started = time.perf_counter()
        for _ in range(500):
            match_invoice(invoice, po, receipt, tolerance=tolerance)
        elapsed = time.perf_counter() - started

        per_match_ms = (elapsed / 500) * 1000
        assert per_match_ms < 5, f"{per_match_ms:.3f}ms per 20-line three-way match is too slow"

    def test_duplicate_detection_does_not_degrade_quadratically(self):
        """Risk assessment scans the vendor's recent invoices.

        A vendor with thousands of prior invoices must not make ingest
        progressively slower, or the busiest customers get the worst latency.
        """
        from datetime import date

        from ledgermind.core.money import Money
        from ledgermind.domain.risk.engine import PriorInvoice, VendorHistory, assess_risk

        def priors(count: int) -> list[PriorInvoice]:
            return [PriorInvoice(id=f"inv_{index}", invoice_number=f"OLD-{index}",
                                 vendor_id="ven_1", amount_minor=1000 + index, currency="USD",
                                 invoice_date=date(2026, 1, 1), po_number=None, status="paid")
                    for index in range(count)]

        history = VendorHistory(is_new=False, is_active=True, bank_recently_changed=False,
                                paid_count=50, mean_amount_minor=5000, max_amount_minor=20_000)

        def measure(count: int) -> float:
            batch = priors(count)
            started = time.perf_counter()
            for _ in range(20):
                assess_risk(amount=Money.from_major("500.00"), invoice_number="NEW-1",
                            vendor_id="ven_1", po_number=None,
                            invoice_date=date(2026, 2, 1), submitted_weekday=1,
                            priors=batch, vendor_history=history)
            return time.perf_counter() - started

        small = measure(100)
        large = measure(1000)
        growth = large / max(small, 1e-6)

        assert growth < 40, f"10x the history cost {growth:.1f}x the time, which looks quadratic"


class TestApiLatency:
    async def test_a_list_endpoint_stays_fast_with_many_rows(self, client, auth, workspace):
        """Guards against an N+1 query behind the invoice list.

        Loading each invoice's lines in a separate round trip is invisible with
        seven rows and crippling with seven hundred.
        """
        for index in range(40):
            await client.post("/api/v1/invoices", headers=auth["clerk"],
                              json={"document_text": document(f"PERF-LIST-{index}")})

        started = time.perf_counter()
        response = await client.get("/api/v1/invoices?limit=50", headers=auth["controller"])
        elapsed = (time.perf_counter() - started) * 1000

        assert response.status_code == 200
        assert response.json()["count"] >= 40
        assert elapsed < 2000, f"listing 40+ invoices took {elapsed:.0f}ms"

    async def test_the_dashboard_aggregates_without_scanning_everything(self, client, auth,
                                                                        workspace):
        for index in range(30):
            await client.post("/api/v1/invoices", headers=auth["clerk"],
                              json={"document_text": document(f"PERF-DASH-{index}")})

        started = time.perf_counter()
        response = await client.get("/api/v1/dashboard", headers=auth["controller"])
        elapsed = (time.perf_counter() - started) * 1000

        assert response.status_code == 200
        assert elapsed < 2000, f"the dashboard took {elapsed:.0f}ms"

    async def test_ingest_latency_is_acceptable_for_a_synchronous_decision(self, client, auth,
                                                                           workspace):
        timings = []
        for index in range(10):
            started = time.perf_counter()
            response = await client.post("/api/v1/invoices", headers=auth["clerk"],
                                         json={"document_text": document(f"PERF-ING-{index}")})
            timings.append((time.perf_counter() - started) * 1000)
            assert response.status_code == 201

        median = sorted(timings)[len(timings) // 2]
        assert median < 1500, f"median ingest {median:.0f}ms is too slow to hold a request open"


class TestConcurrentLoad:
    async def test_concurrent_ingests_all_succeed(self, client, auth, workspace):
        """No lost updates or lock timeouts under simultaneous intake.

        Email intake arrives in bursts, so simultaneous writes are the normal
        case rather than an edge one.
        """
        async def submit(index: int):
            return await client.post("/api/v1/invoices", headers=auth["clerk"],
                                     json={"document_text": document(f"PERF-CONC-{index}")})

        responses = await asyncio.gather(*(submit(index) for index in range(12)))
        statuses = [response.status_code for response in responses]
        assert all(status == 201 for status in statuses), statuses

        ids = {response.json()["invoice"]["id"] for response in responses}
        assert len(ids) == 12, "each submission must create its own invoice"

    async def test_concurrent_approvals_of_one_request_yield_one_decision(self, client, auth,
                                                                          workspace):
        """Two approvers clicking at the same moment: exactly one wins.

        Optimistic concurrency on the approval row is what prevents a
        double-approval, which downstream would mean two scheduled payments.
        """
        pending = (await client.get("/api/v1/approvals", headers=auth["approver"])).json()["items"]
        target = pending[0]["id"]

        async def decide():
            return await client.post(f"/api/v1/approvals/{target}/decide",
                                     headers=auth["approver"], json={"approve": True})

        responses = await asyncio.gather(*(decide() for _ in range(5)),
                                         return_exceptions=True)
        statuses = [r.status_code for r in responses if hasattr(r, "status_code")]
        assert statuses.count(200) == 1, f"exactly one decision should land: {statuses}"
        assert all(status in (200, 409, 422, 403) for status in statuses), statuses
