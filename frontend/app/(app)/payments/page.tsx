"use client";

import Link from "next/link";

import { api } from "@/lib/api";
import { date, dateTime, humanise, money, paymentTone } from "@/lib/format";
import { useResource } from "@/lib/use-resource";
import type { Page, Payment } from "@/lib/types";
import { PageHeader } from "@/components/shell";
import { Banner, Card, Empty, ErrorNote, Loading, Pill, Table, Td } from "@/components/ui";

export default function PaymentsPage() {
  const payments = useResource<Page<Payment>>((signal) =>
    api.get<Page<Payment>>("/api/v1/payments", { limit: 100 }, signal),
  );

  const items = payments.data?.items ?? [];
  const discounts = items.filter((p) => p.discount_captured && p.discount_captured.minor > 0);
  const totalDiscount = discounts.reduce((sum, p) => sum + (p.discount_captured?.minor ?? 0), 0);
  const currency = items[0]?.amount.currency ?? "USD";

  return (
    <>
      <PageHeader
        title="Payments"
        description="Approved invoices queued for the rail, and what happened to them."
      />

      <div className="mb-5">
        <Banner tone="info" title="Payments are simulated in this deployment.">
          No funds move. The rail is behind an interface, so a production deployment swaps in a real
          ACH or SEPA provider without touching the approval or scheduling logic. Every payment
          still carries a reconcilable reference.
        </Banner>
      </div>

      {discounts.length > 0 && (
        <div className="mb-5">
          <Card
            title="Early-payment discounts captured"
            description="Paying inside the discount window instead of holding cash to the due date"
          >
            <p className="font-mono text-xl font-semibold tabular-nums text-state-clear">
              {money({
                minor: totalDiscount,
                currency,
                major: String(totalDiscount / 100),
                display: "",
              })}
            </p>
            <p className="mt-1 text-xs text-ink-muted">
              Across {discounts.length} payment{discounts.length === 1 ? "" : "s"}. A 2/10 net 30
              discount is roughly a 36% annualised return, which is why the scheduler takes it over
              holding the cash.
            </p>
          </Card>
        </div>
      )}

      <Card title="Payment register" description={`${items.length} payment(s)`}>
        {payments.initial ? (
          <Loading />
        ) : payments.error ? (
          <ErrorNote error={payments.error} onRetry={payments.reload} />
        ) : items.length === 0 ? (
          <Empty
            title="No payments scheduled"
            hint="Approve an invoice and schedule it from the invoice page."
          />
        ) : (
          <Table
            head={["Payment", "Invoice", "Amount", "Status", "Scheduled", "Discount", "Reference"]}
          >
            {items.map((payment) => (
              <tr key={payment.id} className="hover:bg-paper/60">
                <Td mono className="text-ink-muted">
                  {payment.id.slice(0, 14)}
                </Td>
                <Td mono>
                  <Link
                    href={`/invoices/${payment.invoice_id}`}
                    className="text-brand hover:text-brand-deep"
                  >
                    {payment.invoice_id.slice(0, 14)}
                  </Link>
                </Td>
                <Td mono>{money(payment.amount)}</Td>
                <Td>
                  <Pill tone={paymentTone(payment.status)}>{humanise(payment.status)}</Pill>
                  {payment.failure_reason && (
                    <div className="mt-0.5 text-[11px] text-state-risk">
                      {payment.failure_reason}
                    </div>
                  )}
                </Td>
                <Td mono className="whitespace-nowrap">
                  {date(payment.scheduled_date)}
                  {payment.settled_at && (
                    <div className="mt-0.5 text-[11px] text-ink-muted">
                      settled {dateTime(payment.settled_at)}
                    </div>
                  )}
                </Td>
                <Td mono className="text-state-clear">
                  {payment.discount_captured ? money(payment.discount_captured) : "—"}
                </Td>
                <Td mono className="text-xs text-ink-muted">
                  {payment.external_reference ?? "—"}
                </Td>
              </tr>
            ))}
          </Table>
        )}
      </Card>
    </>
  );
}
