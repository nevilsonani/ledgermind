"use client";

/**
 * The invoice queue row, shared by every list view.
 *
 * The "Why" column is the point of the whole table: a queue that shows status
 * without the reason forces the operator to open each invoice to find out what
 * is wrong, which is most of the work the product is meant to remove.
 */

import Link from "next/link";

import { date, humanise, invoiceTone, money, riskTone } from "@/lib/format";
import type { InvoiceSummary } from "@/lib/types";
import { Empty, Pill, Table, Td } from "@/components/ui";

export function InvoiceTable({
  invoices,
  emptyTitle = "No invoices",
  emptyHint,
  showStatus = true,
}: {
  invoices: InvoiceSummary[];
  emptyTitle?: string;
  emptyHint?: string;
  showStatus?: boolean;
}) {
  if (invoices.length === 0) return <Empty title={emptyTitle} hint={emptyHint} />;

  const head = ["Invoice", "Vendor", "Amount", ...(showStatus ? ["Status"] : []), "Why", "Due"];

  return (
    <Table head={head}>
      {invoices.map((invoice) => (
        <tr key={invoice.id} className="hover:bg-paper/60">
          <Td mono>
            <Link href={`/invoices/${invoice.id}`} className="text-brand hover:text-brand-deep">
              {invoice.invoice_number || invoice.id.slice(0, 14)}
            </Link>
            {invoice.po_number && (
              <div className="mt-0.5 text-[11px] text-ink-muted">{invoice.po_number}</div>
            )}
          </Td>
          <Td className="max-w-[14rem]">
            <div className="truncate">{invoice.vendor_name || "—"}</div>
            {!invoice.vendor_id && (
              <div className="mt-0.5 text-[11px] text-state-warn">unmatched vendor</div>
            )}
          </Td>
          <Td mono>{money(invoice.total)}</Td>
          {showStatus && (
            <Td>
              <Pill tone={invoiceTone(invoice.status)}>{humanise(invoice.status)}</Pill>
            </Td>
          )}
          <Td className="max-w-[20rem]">
            <div className="flex flex-wrap gap-1">
              {invoice.match_exceptions.map((code) => (
                <Pill key={code} tone="warn" title="Three-way match exception">
                  {humanise(code)}
                </Pill>
              ))}
              {invoice.risk_flags.map((code) => (
                <Pill key={code} tone={riskTone(code)} title="Risk signal">
                  {humanise(code)}
                </Pill>
              ))}
            </div>
            {invoice.match_exceptions.length === 0 && invoice.risk_flags.length === 0 && (
              <span className="text-xs text-ink-muted">{invoice.decision_reason || "—"}</span>
            )}
          </Td>
          <Td mono className="whitespace-nowrap text-ink-muted">
            {date(invoice.due_date)}
          </Td>
        </tr>
      ))}
    </Table>
  );
}
