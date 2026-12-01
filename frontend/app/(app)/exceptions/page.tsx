"use client";

/**
 * The exception queue.
 *
 * This is the only work the product asks a human to do, so the screen is built
 * around triage: the reason is in the row, the invoices are grouped by what is
 * actually wrong with them, and the needs-review queue is separate because
 * keying a bad scan is a different job from adjudicating a price dispute.
 */

import { api } from "@/lib/api";
import { humanise } from "@/lib/format";
import { useResource } from "@/lib/use-resource";
import type { InvoiceSummary, Page } from "@/lib/types";
import { PageHeader } from "@/components/shell";
import { InvoiceTable } from "@/components/invoice-table";
import { Card, ErrorNote, Loading, Pill } from "@/components/ui";

export default function ExceptionsPage() {
  const exceptions = useResource<Page<InvoiceSummary>>((signal) =>
    api.get<Page<InvoiceSummary>>("/api/v1/invoices/exceptions", { limit: 100 }, signal),
  );
  const review = useResource<Page<InvoiceSummary>>((signal) =>
    api.get<Page<InvoiceSummary>>("/api/v1/invoices/needs-review", { limit: 100 }, signal),
  );

  const items = exceptions.data?.items ?? [];

  // Grouped by the first reason, because an operator works a cause at a time:
  // all the price disputes, then all the duplicates.
  const groups = new Map<string, InvoiceSummary[]>();
  for (const invoice of items) {
    const key = invoice.match_exceptions[0] ?? invoice.risk_flags[0] ?? "other";
    groups.set(key, [...(groups.get(key) ?? []), invoice]);
  }
  const ordered = [...groups.entries()].sort((a, b) => b[1].length - a[1].length);

  return (
    <>
      <PageHeader
        title="Exceptions"
        description="Invoices the system would not clear on its own, with the reason attached."
      />

      {exceptions.initial ? (
        <Loading label="Loading the queue" />
      ) : exceptions.error ? (
        <ErrorNote error={exceptions.error} onRetry={exceptions.reload} />
      ) : items.length === 0 ? (
        <Card title="Exception queue">
          <InvoiceTable
            invoices={[]}
            emptyTitle="Nothing to resolve"
            emptyHint="Every invoice either cleared policy on its own or is already with an approver."
          />
        </Card>
      ) : (
        <div className="space-y-5">
          <div className="flex flex-wrap gap-1.5">
            {ordered.map(([reason, group]) => (
              <Pill key={reason} tone="warn">
                {humanise(reason)} · {group.length}
              </Pill>
            ))}
          </div>

          {ordered.map(([reason, group]) => (
            <Card
              key={reason}
              title={humanise(reason)}
              description={`${group.length} invoice${group.length === 1 ? "" : "s"} held for this reason`}
            >
              <InvoiceTable invoices={group} showStatus={false} />
            </Card>
          ))}
        </div>
      )}

      <div className="mt-5">
        <Card
          title="Needs human keying"
          description="Extraction was not confident enough to act on. Correct the fields and the pipeline re-runs."
        >
          {review.initial ? (
            <Loading />
          ) : review.error ? (
            <ErrorNote error={review.error} onRetry={review.reload} />
          ) : (
            <InvoiceTable
              invoices={review.data!.items}
              showStatus={false}
              emptyTitle="Nothing waiting on a human"
              emptyHint="Every document was read with enough confidence to decide on."
            />
          )}
        </Card>
      </div>
    </>
  );
}
