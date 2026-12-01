"""Invoice intake, queues, correction and reprocessing.

``POST /invoices`` is the front door for the whole product: text in, decision
out. It runs the pipeline synchronously so the caller gets the verdict and its
reasoning in the response, and queues the slower follow-up work (notifications,
accounting sync) for the worker.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgermind.api.dependencies import ContainerDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.invoices import (
    CorrectRequest,
    DecisionOut,
    IngestRequest,
    IngestResponse,
    InvoiceDetail,
    InvoiceSummary,
    ProcessResponse,
    RejectRequest,
)
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.invoices.models import InvoiceStatus

router = APIRouter(prefix="/invoices", tags=["invoices"])


@router.post("", response_model=IngestResponse, status_code=status.HTTP_201_CREATED,
             summary="Submit an invoice document and get the decision")
async def ingest(body: IngestRequest, container: ContainerDep,
                 principal: Principal = Depends(requires(Scope.INVOICES_WRITE))) -> IngestResponse:
    result = await container.invoice_service.ingest(
        principal, document_text=body.document_text, source=body.source,
        source_reference=body.source_reference, process_now=not body.defer)
    return IngestResponse(
        invoice=InvoiceDetail.of(result.invoice),
        created=result.created,
        duplicate_of=result.duplicate_of,
        decision=DecisionOut.of(result.decision) if result.decision is not None else None,
    )


@router.get("", response_model=Page[InvoiceSummary], summary="List or search invoices")
async def list_invoices(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.INVOICES_READ)),
    status_filter: Annotated[InvoiceStatus | None, Query(alias="status")] = None,
    vendor_id: Annotated[str | None, Query(max_length=40)] = None,
    search: Annotated[str | None, Query(max_length=120,
                                        description="Matches invoice number, PO number or vendor name.")] = None,
) -> Page[InvoiceSummary]:
    invoices = await container.invoice_service.list(
        principal, status=status_filter.value if status_filter else None,
        vendor_id=vendor_id, search=search, limit=page.limit, offset=page.offset)
    return Page.of([InvoiceSummary.of(i) for i in invoices], limit=page.limit, offset=page.offset)


@router.get("/exceptions", response_model=Page[InvoiceSummary],
            summary="The exception queue -- invoices a human must resolve")
async def list_exceptions(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.INVOICES_READ)),
) -> Page[InvoiceSummary]:
    invoices = await container.invoice_service.list(
        principal, status=InvoiceStatus.EXCEPTION.value, limit=page.limit, offset=page.offset)
    return Page.of([InvoiceSummary.of(i) for i in invoices], limit=page.limit, offset=page.offset)


@router.get("/needs-review", response_model=Page[InvoiceSummary],
            summary="Low-confidence extractions awaiting human keying")
async def list_needs_review(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.INVOICES_READ)),
) -> Page[InvoiceSummary]:
    invoices = await container.invoice_service.list(
        principal, status=InvoiceStatus.NEEDS_REVIEW.value, limit=page.limit, offset=page.offset)
    return Page.of([InvoiceSummary.of(i) for i in invoices], limit=page.limit, offset=page.offset)


@router.get("/{invoice_id}", response_model=InvoiceDetail,
            summary="Full invoice with extraction, match and risk evidence")
async def get_invoice(invoice_id: str, container: ContainerDep,
                      principal: Principal = Depends(requires(Scope.INVOICES_READ))) -> InvoiceDetail:
    return InvoiceDetail.of(await container.invoice_service.get(principal, invoice_id))


@router.patch("/{invoice_id}", response_model=ProcessResponse,
              summary="Correct extracted fields, then re-run the pipeline")
async def correct_invoice(invoice_id: str, body: CorrectRequest, container: ContainerDep,
                          principal: Principal = Depends(requires(Scope.INVOICES_CODE))) -> ProcessResponse:
    lines = [line.model_dump() for line in body.lines] if body.lines is not None else None
    invoice = await container.invoice_service.correct(
        principal, invoice_id, invoice_number=body.invoice_number, vendor_id=body.vendor_id,
        po_number=body.po_number, total_major=body.total_major, gl_code=body.gl_code, lines=lines)

    decision = None
    if body.reprocess and not invoice.status.is_terminal:
        result = await container.invoice_service.reprocess(principal, invoice_id)
        decision = DecisionOut.of(result)
        invoice = await container.invoice_service.get(principal, invoice_id)
    return ProcessResponse(invoice=InvoiceDetail.of(invoice), decision=decision)


@router.post("/{invoice_id}/reprocess", response_model=ProcessResponse,
             summary="Re-run match, policy and risk without changing data")
async def reprocess_invoice(invoice_id: str, container: ContainerDep,
                            principal: Principal = Depends(requires(Scope.INVOICES_WRITE))) -> ProcessResponse:
    result = await container.invoice_service.reprocess(principal, invoice_id)
    invoice = await container.invoice_service.get(principal, invoice_id)
    return ProcessResponse(invoice=InvoiceDetail.of(invoice), decision=DecisionOut.of(result))


@router.post("/{invoice_id}/reject", response_model=InvoiceDetail, summary="Reject an invoice")
async def reject_invoice(invoice_id: str, body: RejectRequest, container: ContainerDep,
                         principal: Principal = Depends(requires(Scope.INVOICES_APPROVE))) -> InvoiceDetail:
    return InvoiceDetail.of(await container.invoice_service.reject(principal, invoice_id, body.reason))
