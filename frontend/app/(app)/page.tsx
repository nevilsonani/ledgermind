"use client";

import Link from "next/link";

import { api } from "@/lib/api";
import {
  date,
  humanise,
  invoiceTone,
  minorWithCurrency,
  money,
  percent,
  riskTone,
} from "@/lib/format";
import { useResource } from "@/lib/use-resource";
import type { Dashboard, InvoiceSummary, Page } from "@/lib/types";
import { PageHeader } from "@/components/shell";
import { Card, Empty, ErrorNote, Loading, Pill, Stat, Table, Td } from "@/components/ui";

export default function DashboardPage() {
  const dashboard = useResource<Dashboard>((signal) =>
    api.get<Dashboard>("/api/v1/dashboard", undefined, signal),
  );
  const exceptions = useResource<Page<InvoiceSummary>>((signal) =>
    api.get<Page<InvoiceSummary>>("/api/v1/invoices/exceptions", { limit: 6 }, signal),
  );

  if (dashboard.initial) return <Loading label="Loading workspace" />;
  if (dashboard.error) return <ErrorNote error={dashboard.error} onRetry={dashboard.reload} />;

  const d = dashboard.data!;
  const currency = d.currency;
  const handled = Object.entries(d.invoice_counts).reduce((sum, [, n]) => sum + n, 0);

  return (
    <>
      <PageHeader
        title="Dashboard"
        description="What the system did on its own, and what it needs you for."
      />

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Stat
          label="Touchless rate"
          value={percent(d.touchless_rate)}
          sub="Processed with no human touch"
          tone={d.touchless_rate >= 0.6 ? "clear" : d.touchless_rate >= 0.3 ? "warn" : "risk"}
          hint="The share of handled invoices that cleared without anyone opening them. The headline AP automation metric."
        />
        <Stat
          label="Open payable"
          value={minorWithCurrency(d.open_payable_minor, currency)}
          sub={`${d.overdue_count} overdue`}
          tone={d.overdue_count > 0 ? "warn" : "clear"}
          hint="Approved, scheduled, awaiting approval and in exception — everything still owed."
        />
        <Stat
          label="Exceptions"
          value={d.exceptions_count}
          sub="Waiting on a human"
          tone={d.exceptions_count > 0 ? "warn" : "clear"}
        />
        <Stat
          label="Awaiting approval"
          value={d.pending_approvals}
          sub={`${minorWithCurrency(d.scheduled_minor, currency)} scheduled`}
          tone={d.pending_approvals > 0 ? "info" : "clear"}
        />
      </div>

      <div className="mt-5 grid gap-5 xl:grid-cols-3">
        <Card
          title="Invoice pipeline"
          description={`${handled} invoice${handled === 1 ? "" : "s"} in the workspace`}
          className="xl:col-span-1"
        >
          {handled === 0 ? (
            <Empty title="No invoices yet" hint="Submit one and the decision comes back with it." />
          ) : (
            <ul className="space-y-2">
              {Object.entries(d.invoice_counts)
                .sort((a, b) => b[1] - a[1])
                .map(([status, count]) => (
                  <li key={status} className="flex items-center gap-3">
                    <span className="w-36 shrink-0">
                      <Pill tone={invoiceTone(status)}>{humanise(status)}</Pill>
                    </span>
                    <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-paper-line">
                      <span
                        className="block h-full rounded-full bg-brand/70"
                        style={{ width: `${Math.round((count / handled) * 100)}%` }}
                      />
                    </span>
                    <span className="w-8 shrink-0 text-right font-mono text-sm tabular-nums text-ink">
                      {count}
                    </span>
                  </li>
                ))}
            </ul>
          )}
        </Card>

        <Card
          title="Cash out, next 30 days"
          description="Grouped by week from the due dates on open invoices"
          className="xl:col-span-2"
        >
          {d.cash_forecast.length === 0 ? (
            <Empty title="Nothing due in the next 30 days" />
          ) : (
            <Forecast currency={currency} buckets={d.cash_forecast} />
          )}
        </Card>
      </div>

      <div className="mt-5 grid gap-5 xl:grid-cols-3">
        <Card
          title="Needs your attention"
          description="The exception queue, newest first"
          actions={
            <Link
              href="/exceptions"
              className="text-xs font-medium text-brand hover:text-brand-deep"
            >
              View all →
            </Link>
          }
          className="xl:col-span-2"
        >
          {exceptions.initial ? (
            <Loading />
          ) : exceptions.error ? (
            <ErrorNote error={exceptions.error} onRetry={exceptions.reload} />
          ) : exceptions.data!.items.length === 0 ? (
            <Empty
              title="Nothing in exception"
              hint="Every invoice either cleared policy or is already with an approver."
            />
          ) : (
            <Table head={["Invoice", "Vendor", "Amount", "Why", "Due"]}>
              {exceptions.data!.items.map((invoice) => (
                <tr key={invoice.id} className="hover:bg-paper/60">
                  <Td mono>
                    <Link
                      href={`/invoices/${invoice.id}`}
                      className="text-brand hover:text-brand-deep"
                    >
                      {invoice.invoice_number || invoice.id.slice(0, 12)}
                    </Link>
                  </Td>
                  <Td className="max-w-[12rem] truncate">{invoice.vendor_name || "—"}</Td>
                  <Td mono>{money(invoice.total)}</Td>
                  <Td>
                    <div className="flex flex-wrap gap-1">
                      {invoice.match_exceptions.map((code) => (
                        <Pill key={code} tone="warn">
                          {humanise(code)}
                        </Pill>
                      ))}
                      {invoice.risk_flags.map((code) => (
                        <Pill key={code} tone={riskTone(code)}>
                          {humanise(code)}
                        </Pill>
                      ))}
                      {invoice.risk_flags.length === 0 &&
                        invoice.match_exceptions.length === 0 && (
                          <span className="text-xs text-ink-muted">
                            {invoice.decision_reason.slice(0, 60) || "—"}
                          </span>
                        )}
                    </div>
                  </Td>
                  <Td mono className="text-ink-muted">
                    {date(invoice.due_date)}
                  </Td>
                </tr>
              ))}
            </Table>
          )}
        </Card>

        <div className="space-y-5">
          <Card title="Top spend by GL" description="Posted amounts this workspace">
            {d.top_gl.length === 0 ? (
              <Empty title="No coded spend yet" />
            ) : (
              <ul className="space-y-2">
                {d.top_gl.slice(0, 6).map((row, index) => (
                  <li
                    key={`${row.gl_code ?? "unassigned"}-${index}`}
                    className="flex items-baseline justify-between gap-3 text-sm"
                  >
                    <span className="font-mono text-ink">{row.gl_code ?? "unassigned"}</span>
                    <span className="font-mono tabular-nums text-ink-muted">
                      {minorWithCurrency(row.amount_minor ?? 0, currency)}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Card>

          <Card title="Background work" description="The durable queue behind the pipeline">
            {Object.keys(d.jobs).length === 0 ? (
              <Empty title="Queue empty" hint="Nothing pending, nothing failed." />
            ) : (
              <ul className="space-y-1.5 text-sm">
                {Object.entries(d.jobs).map(([status, count]) => (
                  <li key={status} className="flex items-center justify-between gap-3">
                    <Pill
                      tone={
                        status === "dead_letter"
                          ? "risk"
                          : status === "failed"
                            ? "warn"
                            : status === "succeeded"
                              ? "clear"
                              : "hold"
                      }
                    >
                      {humanise(status)}
                    </Pill>
                    <span className="font-mono tabular-nums text-ink">{count}</span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>
      </div>
    </>
  );
}

function Forecast({
  currency,
  buckets,
}: {
  currency: string;
  buckets: Dashboard["cash_forecast"];
}) {
  const max = Math.max(...buckets.map((b) => b.amount_minor ?? 0), 1);
  return (
    <div className="flex h-40 items-stretch gap-3">
      {buckets.map((bucket, index) => {
        const amount = bucket.amount_minor ?? 0;
        const overdue = (bucket.bucket ?? "").toLowerCase() === "overdue";
        // The column is full height and the bar sizes itself inside it. A
        // percentage height on the bar alone resolves against an auto-height
        // parent and collapses to nothing.
        return (
          <div
            key={`${bucket.bucket}-${index}`}
            className="flex h-full flex-1 flex-col items-center justify-end gap-1.5"
          >
            <span className="font-mono text-[11px] tabular-nums text-ink-muted">
              {minorWithCurrency(amount, currency).replace(` ${currency}`, "")}
            </span>
            <div
              className={`w-full max-w-[4.5rem] rounded-t ${overdue ? "bg-state-risk/70" : "bg-brand/70"}`}
              style={{ height: `${Math.max(3, Math.round((amount / max) * 100))}%` }}
              title={`${bucket.bucket ?? ""}: ${minorWithCurrency(amount, currency)}`}
            />
            <span className="whitespace-nowrap text-[11px] text-ink-muted">
              {bucket.bucket ?? "—"}
            </span>
          </div>
        );
      })}
    </div>
  );
}
