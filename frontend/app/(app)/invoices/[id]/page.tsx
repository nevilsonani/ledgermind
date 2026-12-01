"use client";

/**
 * The invoice detail: the evidence pane.
 *
 * This screen exists so an approver never has to take the system's word for
 * anything. The extracted fields show their confidence and whether a human or
 * the extractor supplied them; the match breakdown names the offending line;
 * the risk signals are listed with their severity; and the source document
 * sits alongside, so the invoice can be checked against what actually arrived.
 */

import { use, useState } from "react";
import Link from "next/link";

import { api } from "@/lib/api";
import {
  confidenceTone,
  date,
  dateTime,
  humanise,
  invoiceTone,
  money,
  riskTone,
} from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type {
  Approval,
  InvoiceDetail,
  Page,
  ProcessResponse,
  ScheduleResponse,
} from "@/lib/types";
import { useSession } from "@/components/session";
import { PageHeader } from "@/components/shell";
import {
  Banner,
  Button,
  Card,
  Detail,
  Empty,
  ErrorNote,
  Field,
  Loading,
  Meter,
  Pill,
  Table,
  Td,
  inputClass,
} from "@/components/ui";

export default function InvoiceDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const { can, user } = useSession();
  const [tab, setTab] = useState<"evidence" | "document" | "trail">("evidence");

  const invoice = useResource<InvoiceDetail>(
    (signal) => api.get<InvoiceDetail>(`/api/v1/invoices/${id}`, undefined, signal),
    [id],
  );
  const approvals = useResource<Page<Approval>>(
    (signal) => api.get<Page<Approval>>("/api/v1/approvals", { limit: 100 }, signal),
    [id],
  );
  const { busy, error: actionError, run } = useAction();

  if (invoice.initial) return <Loading label="Loading invoice" />;
  if (invoice.error) return <ErrorNote error={invoice.error} onRetry={invoice.reload} />;

  const inv = invoice.data!;
  const match = inv.match_summary ?? {};
  const pending = (approvals.data?.items ?? []).find((a) => a.invoice_id === inv.id);
  const reload = () => {
    invoice.reload();
    approvals.reload();
  };

  return (
    <>
      <PageHeader
        title={inv.invoice_number || inv.id}
        description={`${inv.vendor_name || "Unmatched vendor"} · received ${dateTime(inv.received_at)}`}
        actions={
          <div className="flex items-center gap-2">
            <Pill tone={invoiceTone(inv.status)}>{humanise(inv.status)}</Pill>
            {can("invoices:write") && !["paid", "rejected", "void"].includes(inv.status) && (
              <Button
                variant="secondary"
                busy={busy === "reprocess"}
                onClick={() =>
                  void run(
                    "reprocess",
                    () => api.post<ProcessResponse>(`/api/v1/invoices/${inv.id}/reprocess`),
                    reload,
                  )
                }
                title="Re-run match, policy and risk against the current master data"
              >
                Re-run decision
              </Button>
            )}
            {can("payments:execute") && inv.status === "approved" && (
              <Button
                variant="primary"
                busy={busy === "pay"}
                onClick={() =>
                  void run(
                    "pay",
                    () =>
                      api.post<ScheduleResponse>(
                        "/api/v1/payments",
                        { invoice_id: inv.id },
                        { idempotencyKey: `ui-pay-${inv.id}` },
                      ),
                    reload,
                  )
                }
              >
                Schedule payment
              </Button>
            )}
          </div>
        }
      />

      <ErrorNote error={actionError} />

      {inv.decision_reason && (
        <div className="mb-5">
          <Banner tone={invoiceTone(inv.status) === "clear" ? "clear" : "warn"} title="Decision">
            {inv.decision_reason}
          </Banner>
        </div>
      )}

      {inv.rejected_reason && (
        <div className="mb-5">
          <Banner tone="risk" title="Rejected">
            {inv.rejected_reason}
          </Banner>
        </div>
      )}

      <div className="grid gap-5 xl:grid-cols-3">
        <div className="space-y-5 xl:col-span-2">
          <div className="flex gap-1 border-b border-paper-line">
            {(
              [
                ["evidence", "Evidence"],
                ["document", "Source document"],
                ["trail", "Audit trail"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                onClick={() => setTab(key)}
                className={`-mb-px border-b-2 px-3 py-2 text-sm font-medium transition ${
                  tab === key
                    ? "border-brand text-ink"
                    : "border-transparent text-ink-muted hover:text-ink"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {tab === "evidence" && (
            <>
              <Card
                title="Extracted fields"
                description={
                  inv.extraction
                    ? `Model: ${inv.extraction.model} · overall confidence ${Math.round(inv.extraction.overall_confidence * 100)}%`
                    : "Not yet extracted"
                }
              >
                {!inv.extraction ? (
                  <Empty title="No extraction recorded" />
                ) : (
                  <>
                    {inv.extraction.needs_review_reasons.length > 0 && (
                      <div className="mb-3">
                        <Banner tone="warn" title="Routed for human review">
                          <ul className="list-inside list-disc space-y-0.5">
                            {inv.extraction.needs_review_reasons.map((reason, index) => (
                              <li key={index}>{reason}</li>
                            ))}
                          </ul>
                        </Banner>
                      </div>
                    )}
                    <Table head={["Field", "Value", "Confidence", "Source"]}>
                      {inv.extraction.fields.map((field) => (
                        <tr key={field.field}>
                          <Td className="text-ink-muted">{humanise(field.field)}</Td>
                          <Td mono>{field.value || "—"}</Td>
                          <Td>
                            <Meter value={field.confidence} tone={confidenceTone(field.confidence)} />
                          </Td>
                          <Td>
                            <Pill tone={field.source === "human" ? "brand" : "hold"}>
                              {field.source}
                            </Pill>
                          </Td>
                        </tr>
                      ))}
                    </Table>
                  </>
                )}
              </Card>

              <Card
                title="Three-way match"
                description={
                  match.match_type
                    ? `${humanise(match.match_type)} · ${humanise(match.status ?? "unknown")}`
                    : "No purchase order associated"
                }
              >
                {match.explanation && (
                  <p className="mb-3 text-sm text-ink">{match.explanation}</p>
                )}
                {(match.exceptions ?? []).length > 0 && (
                  <div className="mb-3 flex flex-wrap gap-1.5">
                    {match.exceptions!.map((code) => (
                      <Pill key={code} tone="warn">
                        {humanise(code)}
                      </Pill>
                    ))}
                  </div>
                )}
                {(match.lines ?? []).length === 0 ? (
                  <Empty
                    title="No line comparison"
                    hint="Either no PO was found, or the invoice carries no line detail."
                  />
                ) : (
                  <Table head={["Inv line", "PO line", "Result", "Detail"]}>
                    {match.lines!.map((line) => (
                      <tr key={line.invoice_line_no}>
                        <Td mono>{line.invoice_line_no}</Td>
                        <Td mono className="text-ink-muted">
                          {line.po_line_no ?? "—"}
                        </Td>
                        <Td>
                          <Pill tone={line.status === "matched" ? "clear" : "warn"}>
                            {humanise(line.status)}
                          </Pill>
                        </Td>
                        <Td className="text-xs text-ink-muted">{line.detail || "—"}</Td>
                      </tr>
                    ))}
                  </Table>
                )}
              </Card>

              <Card title="Invoice lines" description={`${inv.lines.length} line(s)`}>
                {inv.lines.length === 0 ? (
                  <Empty title="No line detail extracted" />
                ) : (
                  <Table head={["#", "Description", "Qty", "Unit price", "Amount", "GL"]}>
                    {inv.lines.map((line) => (
                      <tr key={line.line_no}>
                        <Td mono className="text-ink-muted">
                          {line.line_no}
                        </Td>
                        <Td>{line.description}</Td>
                        <Td mono>{line.quantity}</Td>
                        <Td mono>{money(line.unit_price)}</Td>
                        <Td mono>{money(line.amount)}</Td>
                        <Td mono className="text-ink-muted">
                          {line.gl_code ?? "—"}
                        </Td>
                      </tr>
                    ))}
                  </Table>
                )}
              </Card>
            </>
          )}

          {tab === "document" && (
            <Card
              title="Source document"
              description="Exactly what was submitted. Nothing here is interpreted."
            >
              {inv.document_text ? (
                <pre className="max-h-[32rem] overflow-auto rounded-md bg-ink p-4 font-mono text-xs leading-relaxed text-paper">
                  {inv.document_text}
                </pre>
              ) : (
                <Empty title="No document text stored" />
              )}
            </Card>
          )}

          {tab === "trail" && <AuditTrail resourceId={inv.id} canRead={can("audit:read")} />}
        </div>

        <div className="space-y-5">
          <Card title="Header">
            <dl className="grid grid-cols-2 gap-x-4 gap-y-3">
              <Detail label="Total" mono>
                {money(inv.total)}
              </Detail>
              <Detail label="Tax" mono>
                {money(inv.tax)}
              </Detail>
              <Detail label="Invoice date" mono>
                {date(inv.invoice_date)}
              </Detail>
              <Detail label="Due date" mono>
                {date(inv.due_date)}
              </Detail>
              <Detail label="PO" mono>
                {inv.po_number ?? "—"}
              </Detail>
              <Detail label="GL code" mono>
                {inv.gl_code ?? "—"}
              </Detail>
              <Detail label="Source">{humanise(inv.source)}</Detail>
              <Detail label="Vendor">
                {inv.vendor_id ? (
                  <Link href="/vendors" className="text-brand hover:text-brand-deep">
                    {inv.vendor_name}
                  </Link>
                ) : (
                  <span className="text-state-warn">unmatched</span>
                )}
              </Detail>
            </dl>
          </Card>

          {inv.risk_flags.length > 0 && (
            <Card title="Risk signals" description="Why this invoice was not trusted blindly">
              <div className="flex flex-wrap gap-1.5">
                {inv.risk_flags.map((code) => (
                  <Pill key={code} tone={riskTone(code)}>
                    {humanise(code)}
                  </Pill>
                ))}
              </div>
            </Card>
          )}

          {pending && (
            <ApprovalPanel
              approval={pending}
              canApprove={can("invoices:approve")}
              onDone={reload}
            />
          )}

          <Card title="Provenance" description="Who touched this, and when">
            <dl className="space-y-3">
              <Detail label="Entered by" mono>
                {inv.created_by ?? "—"}
              </Detail>
              <Detail label="Coded by" mono>
                {inv.coded_by ?? "—"}
              </Detail>
              <Detail label="Approved by" mono>
                {inv.approved_by.length > 0 ? inv.approved_by.join(", ") : "—"}
              </Detail>
              <Detail label="Content hash" mono>
                <span className="break-all text-xs">{inv.content_hash.slice(0, 24)}…</span>
              </Detail>
              <Detail label="Version" mono>
                {inv.version}
              </Detail>
            </dl>
          </Card>

          {can("invoices:code") && !["paid", "rejected", "void"].includes(inv.status) && (
            <CorrectionPanel invoice={inv} onDone={reload} />
          )}
        </div>
      </div>
    </>
  );
}

/**
 * The approve/reject control.
 *
 * It renders the server's own verdict on whether this caller may act, so the
 * reason a button is disabled is the reason the API would give -- not a guess
 * the client made from the role.
 */
function ApprovalPanel({
  approval,
  canApprove,
  onDone,
}: {
  approval: Approval;
  canApprove: boolean;
  onDone: () => void;
}) {
  const [note, setNote] = useState("");
  const { busy, error, run } = useAction();
  const allowed = canApprove && approval.can_i_approve === true;

  function decide(approve: boolean) {
    void run(
      approve ? "approve" : "reject",
      () =>
        api.post<Approval>(`/api/v1/approvals/${approval.id}/decide`, {
          approve,
          note: note.trim(),
        }),
      onDone,
    );
  }

  return (
    <Card title="Awaiting approval" description={approval.reason}>
      <dl className="mb-3 space-y-2">
        <Detail label="Amount" mono>
          {money(approval.amount)}
        </Detail>
        <Detail label="Required role">{humanise(approval.required_role)}</Detail>
      </dl>

      {!allowed && (
        <div className="mb-3">
          <Banner tone="hold" title="You cannot action this">
            {approval.blocked_reason ??
              "Your role or approval limit does not cover this request."}
          </Banner>
        </div>
      )}

      {allowed && (
        <div className="space-y-3">
          <Field label="Note" hint="Stored on the audit trail with your decision.">
            <input
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="e.g. price rise agreed with procurement"
              className={inputClass}
            />
          </Field>
          <ErrorNote error={error} />
          <div className="flex gap-2">
            <Button variant="primary" busy={busy === "approve"} onClick={() => decide(true)}>
              Approve
            </Button>
            <Button variant="danger" busy={busy === "reject"} onClick={() => decide(false)}>
              Reject
            </Button>
          </div>
        </div>
      )}
    </Card>
  );
}

/** Human correction of what extraction got wrong, followed by a re-run. */
function CorrectionPanel({
  invoice,
  onDone,
}: {
  invoice: InvoiceDetail;
  onDone: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({
    invoice_number: invoice.invoice_number,
    po_number: invoice.po_number ?? "",
    total_major: invoice.total ? invoice.total.major : "",
    gl_code: invoice.gl_code ?? "",
  });
  const { busy, error, run } = useAction();

  function submit(event: React.FormEvent) {
    event.preventDefault();
    void run(
      "correct",
      () =>
        api.patch<ProcessResponse>(`/api/v1/invoices/${invoice.id}`, {
          invoice_number: form.invoice_number || undefined,
          po_number: form.po_number || undefined,
          total_major: form.total_major || undefined,
          gl_code: form.gl_code || undefined,
          reprocess: true,
        }),
      () => {
        setOpen(false);
        onDone();
      },
    );
  }

  return (
    <Card
      title="Correct and re-run"
      description="A corrected field is recorded as human-sourced at full confidence."
      actions={
        <Button variant="ghost" onClick={() => setOpen((o) => !o)}>
          {open ? "Cancel" : "Edit"}
        </Button>
      }
    >
      {!open ? (
        <p className="text-xs text-ink-muted">
          Fix what the extractor misread, and the pipeline re-evaluates the match, the policy and
          the risk against the new values.
        </p>
      ) : (
        <form onSubmit={submit} className="space-y-3">
          <Field label="Invoice number">
            <input
              value={form.invoice_number}
              onChange={(event) => setForm({ ...form, invoice_number: event.target.value })}
              className={inputClass}
            />
          </Field>
          <Field label="PO number">
            <input
              value={form.po_number}
              onChange={(event) => setForm({ ...form, po_number: event.target.value })}
              className={inputClass}
            />
          </Field>
          <Field label="Total" hint="A decimal string in major units, e.g. 1234.56.">
            <input
              value={form.total_major}
              onChange={(event) => setForm({ ...form, total_major: event.target.value })}
              inputMode="decimal"
              className={`${inputClass} font-mono`}
            />
          </Field>
          <Field label="GL code">
            <input
              value={form.gl_code}
              onChange={(event) => setForm({ ...form, gl_code: event.target.value })}
              className={`${inputClass} font-mono`}
            />
          </Field>
          <ErrorNote error={error} />
          <Button type="submit" variant="primary" busy={busy === "correct"}>
            Save and re-run
          </Button>
        </form>
      )}
    </Card>
  );
}

function AuditTrail({ resourceId, canRead }: { resourceId: string; canRead: boolean }) {
  const events = useResource<Page<import("@/lib/types").AuditEvent>>(
    (signal) =>
      canRead
        ? api.get("/api/v1/audit", { resource_id: resourceId, limit: 50 }, signal)
        : Promise.resolve({ items: [], count: 0, limit: 0, offset: 0, has_more: false }),
    [resourceId, canRead],
  );

  if (!canRead) {
    return (
      <Card title="Audit trail">
        <Empty
          title="You do not have audit:read"
          hint="The trail names who did what, so it is held separately from ordinary read access."
        />
      </Card>
    );
  }
  if (events.initial) return <Card title="Audit trail"><Loading /></Card>;
  if (events.error)
    return (
      <Card title="Audit trail">
        <ErrorNote error={events.error} onRetry={events.reload} />
      </Card>
    );

  return (
    <Card title="Audit trail" description="Append-only. Every automated decision is in here too.">
      {events.data!.items.length === 0 ? (
        <Empty title="No events recorded against this invoice" />
      ) : (
        <ol className="space-y-3">
          {events.data!.items.map((event) => (
            <li key={event.id} className="flex gap-3">
              <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-brand/60" />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-2">
                  <span className="font-mono text-sm text-ink">{event.action}</span>
                  <span className="text-xs text-ink-muted">{dateTime(event.created_at)}</span>
                  <Pill tone={event.actor_kind === "user" ? "brand" : "hold"}>
                    {event.actor_kind ?? "system"}
                  </Pill>
                </div>
                {event.summary && <p className="mt-0.5 text-sm text-ink-muted">{event.summary}</p>}
                <p className="mt-0.5 font-mono text-[11px] text-ink-muted/70">
                  {event.actor_id ?? "—"} · {event.correlation_id ?? "—"}
                </p>
              </div>
            </li>
          ))}
        </ol>
      )}
    </Card>
  );
}
