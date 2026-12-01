"use client";

import { useState } from "react";

import { api } from "@/lib/api";
import { useAction, useResource } from "@/lib/use-resource";
import type { IngestResponse, InvoiceStatus, InvoiceSummary, Page } from "@/lib/types";
import { useSession } from "@/components/session";
import { PageHeader } from "@/components/shell";
import { InvoiceTable } from "@/components/invoice-table";
import {
  Banner,
  Button,
  Card,
  ErrorNote,
  Field,
  Loading,
  Pill,
  inputClass,
} from "@/components/ui";
import { humanise } from "@/lib/format";

const STATUSES: Array<InvoiceStatus | ""> = [
  "",
  "needs_review",
  "exception",
  "pending_approval",
  "approved",
  "scheduled",
  "paid",
  "rejected",
];

const PAGE_SIZE = 25;

export default function InvoicesPage() {
  const { can } = useSession();
  const [status, setStatus] = useState<InvoiceStatus | "">("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [showUpload, setShowUpload] = useState(false);

  const invoices = useResource<Page<InvoiceSummary>>(
    (signal) =>
      api.get<Page<InvoiceSummary>>(
        "/api/v1/invoices",
        { status: status || undefined, search: query || undefined, limit: PAGE_SIZE, offset },
        signal,
      ),
    [status, query, offset],
  );

  return (
    <>
      <PageHeader
        title="Invoices"
        description="Everything the workspace has received, and what the system decided about it."
        actions={
          can("invoices:write") && (
            <Button variant="primary" onClick={() => setShowUpload((open) => !open)}>
              {showUpload ? "Close" : "Submit an invoice"}
            </Button>
          )
        }
      />

      {showUpload && (
        <div className="mb-5">
          <SubmitInvoice
            onDone={() => {
              setOffset(0);
              invoices.reload();
            }}
          />
        </div>
      )}

      <Card
        title="Queue"
        description={
          invoices.data
            ? `${invoices.data.count} shown${invoices.data.has_more ? ", more available" : ""}`
            : undefined
        }
        actions={
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setOffset(0);
              setQuery(search.trim());
            }}
            className="flex items-center gap-2"
          >
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Invoice, PO or vendor"
              className={`${inputClass} w-56`}
              aria-label="Search invoices"
            />
            <Button type="submit" variant="secondary">
              Search
            </Button>
          </form>
        }
      >
        <div className="mb-3 flex flex-wrap gap-1.5">
          {STATUSES.map((value) => (
            <button
              key={value || "all"}
              onClick={() => {
                setOffset(0);
                setStatus(value);
              }}
              className={`rounded-full px-2.5 py-1 text-xs font-medium transition ${
                status === value
                  ? "bg-ink text-white"
                  : "bg-paper text-ink-muted hover:bg-paper-line hover:text-ink"
              }`}
            >
              {value ? humanise(value) : "All"}
            </button>
          ))}
        </div>

        {invoices.initial ? (
          <Loading />
        ) : invoices.error ? (
          <ErrorNote error={invoices.error} onRetry={invoices.reload} />
        ) : (
          <>
            <InvoiceTable
              invoices={invoices.data!.items}
              emptyTitle={query || status ? "Nothing matches that filter" : "No invoices yet"}
              emptyHint={
                query || status
                  ? "Clear the filter to see the whole queue."
                  : "Submit a document and the decision comes back with it."
              }
            />
            {(offset > 0 || invoices.data!.has_more) && (
              <div className="mt-3 flex items-center justify-between border-t border-paper-line pt-3">
                <Button
                  variant="secondary"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  ← Previous
                </Button>
                <span className="font-mono text-xs text-ink-muted">
                  {offset + 1}–{offset + invoices.data!.count}
                </span>
                <Button
                  variant="secondary"
                  disabled={!invoices.data!.has_more}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  Next →
                </Button>
              </div>
            )}
          </>
        )}
      </Card>
    </>
  );
}

const SAMPLE = `Remit To: Northwind Industrial Supply Co.

INVOICE

Invoice Number: INV-2026-00501
Invoice Date: 2026-02-03
Purchase Order #: PO-88213
Terms: Net 30

Bill To: Acme Corp, Accounts Payable

Description                           Qty      Unit Price        Amount
Stainless bolts M8 x 40mm             100           1.20          120.00

                                            Total Due:       $120.00
`;

/**
 * Document intake.
 *
 * Submission is synchronous: the decision and its reasoning come back in the
 * same response, which is the fastest possible feedback loop for a clerk
 * keying a stack of invoices.
 */
function SubmitInvoice({ onDone }: { onDone: () => void }) {
  const [text, setText] = useState("");
  const [result, setResult] = useState<IngestResponse | null>(null);
  const { busy, error, run } = useAction();

  function submit(event: React.FormEvent) {
    event.preventDefault();
    void run("ingest", async () => {
      const response = await api.post<IngestResponse>("/api/v1/invoices", {
        document_text: text,
        source: "upload",
      });
      setResult(response);
      onDone();
    });
  }

  return (
    <Card
      title="Submit an invoice"
      description="Paste the document text — OCR output, an email body, or a typed invoice."
      actions={
        <Button variant="ghost" onClick={() => setText(SAMPLE)}>
          Use a sample
        </Button>
      }
    >
      <form onSubmit={submit} className="space-y-3">
        <Field
          label="Document"
          hint="Nothing is inferred from the filename or the sender — only the text is read."
        >
          <textarea
            value={text}
            onChange={(event) => setText(event.target.value)}
            rows={12}
            required
            placeholder="Invoice Number: …"
            className={`${inputClass} font-mono text-xs leading-relaxed`}
          />
        </Field>

        <ErrorNote error={error} />

        <div className="flex items-center gap-2">
          <Button type="submit" variant="primary" busy={busy === "ingest"} disabled={!text.trim()}>
            Submit and decide
          </Button>
          {text && (
            <Button variant="ghost" onClick={() => setText("")}>
              Clear
            </Button>
          )}
        </div>
      </form>

      {result && <DecisionResult result={result} />}
    </Card>
  );
}

function DecisionResult({ result }: { result: IngestResponse }) {
  const decision = result.decision;
  const tone =
    result.invoice.status === "approved"
      ? "clear"
      : result.invoice.status === "rejected"
        ? "risk"
        : "warn";

  return (
    <div className="mt-4 space-y-3 border-t border-paper-line pt-4">
      {!result.created && (
        <Banner tone="info" title="This exact document was already submitted.">
          Returning the original invoice rather than creating a second one.
          {result.duplicate_of && (
            <span className="font-mono"> ({result.duplicate_of})</span>
          )}
        </Banner>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <Pill tone={tone}>{humanise(result.invoice.status)}</Pill>
        {decision && <Pill tone="brand">{humanise(decision.outcome)}</Pill>}
        <span className="font-mono text-xs text-ink-muted">{result.invoice.id}</span>
      </div>

      {decision && (
        <ul className="space-y-1">
          {decision.reasons.map((reason, index) => (
            <li key={index} className="flex gap-2 text-sm text-ink">
              <span className="text-ink-muted">·</span>
              {reason}
            </li>
          ))}
        </ul>
      )}

      <a
        href={`/invoices/${result.invoice.id}`}
        className="inline-block text-sm font-medium text-brand hover:text-brand-deep"
      >
        Open the invoice →
      </a>
    </div>
  );
}
