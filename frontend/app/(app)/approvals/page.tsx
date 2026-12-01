"use client";

/**
 * The approval queue.
 *
 * Every row carries the server's own answer to "may *I* action this?" and, if
 * not, why. That matters more than it looks: the commonest reason an approver
 * is blocked is segregation of duties, and an unexplained disabled button
 * reads as a bug rather than a control.
 */

import { useState } from "react";
import Link from "next/link";

import { api } from "@/lib/api";
import { dateTime, humanise, money } from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type { Approval, Page } from "@/lib/types";
import { useSession } from "@/components/session";
import { PageHeader } from "@/components/shell";
import {
  Button,
  Card,
  Empty,
  ErrorNote,
  Loading,
  Pill,
  Table,
  Td,
  inputClass,
} from "@/components/ui";

export default function ApprovalsPage() {
  const { can, user } = useSession();
  const [mineOnly, setMineOnly] = useState(false);

  const approvals = useResource<Page<Approval>>(
    (signal) =>
      api.get<Page<Approval>>("/api/v1/approvals", { mine_only: mineOnly, limit: 100 }, signal),
    [mineOnly],
  );

  const items = approvals.data?.items ?? [];
  const actionable = items.filter((a) => a.can_i_approve === true);
  const blocked = items.filter((a) => a.can_i_approve !== true);

  return (
    <>
      <PageHeader
        title="Approvals"
        description="Spend the system escalated, and what it needs from you."
        actions={
          <label className="flex items-center gap-2 text-sm text-ink-muted">
            <input
              type="checkbox"
              checked={mineOnly}
              onChange={(event) => setMineOnly(event.target.checked)}
              className="h-3.5 w-3.5 rounded border-paper-line text-brand focus:ring-brand/30"
            />
            Only what I can action
          </label>
        }
      />

      {user?.approval_limit_minor !== null && user?.approval_limit_minor !== undefined && (
        <p className="mb-4 text-xs text-ink-muted">
          Your personal approval limit is{" "}
          <span className="font-mono text-ink">
            {(user.approval_limit_minor / 100).toLocaleString("en-US", {
              minimumFractionDigits: 2,
            })}
          </span>
          . Anything above it escalates, regardless of your role.
        </p>
      )}

      {approvals.initial ? (
        <Loading label="Loading approvals" />
      ) : approvals.error ? (
        <ErrorNote error={approvals.error} onRetry={approvals.reload} />
      ) : items.length === 0 ? (
        <Card title="Pending approvals">
          <Empty
            title="Nothing waiting"
            hint="Every invoice either cleared automatically or has already been decided."
          />
        </Card>
      ) : (
        <div className="space-y-5">
          <Card
            title="Waiting on you"
            description={`${actionable.length} request${actionable.length === 1 ? "" : "s"} you are authorised to decide`}
          >
            {actionable.length === 0 ? (
              <Empty
                title="Nothing for you to decide"
                hint="The requests below need a different approver."
              />
            ) : (
              <div className="space-y-3">
                {actionable.map((approval) => (
                  <ApprovalRow
                    key={approval.id}
                    approval={approval}
                    canApprove={can("invoices:approve")}
                    onDone={approvals.reload}
                  />
                ))}
              </div>
            )}
          </Card>

          {blocked.length > 0 && (
            <Card
              title="Waiting on someone else"
              description="Shown for visibility. The reason each one is closed to you is stated."
            >
              <Table head={["Invoice", "Amount", "Needs", "Why not you", "Raised"]}>
                {blocked.map((approval) => (
                  <tr key={approval.id}>
                    <Td mono>
                      <Link
                        href={`/invoices/${approval.invoice_id}`}
                        className="text-brand hover:text-brand-deep"
                      >
                        {approval.invoice_id.slice(0, 14)}
                      </Link>
                    </Td>
                    <Td mono>{money(approval.amount)}</Td>
                    <Td>
                      <Pill tone="hold">{humanise(approval.required_role)}</Pill>
                    </Td>
                    <Td className="max-w-[20rem] text-xs text-ink-muted">
                      {approval.blocked_reason ?? "—"}
                    </Td>
                    <Td mono className="whitespace-nowrap text-ink-muted">
                      {dateTime(approval.created_at)}
                    </Td>
                  </tr>
                ))}
              </Table>
            </Card>
          )}
        </div>
      )}
    </>
  );
}

function ApprovalRow({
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
    <div className="rounded-card border border-paper-line bg-paper px-4 py-3.5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="font-mono text-base font-semibold tabular-nums text-ink">
              {money(approval.amount)}
            </span>
            <Pill tone="hold">{humanise(approval.required_role)} or higher</Pill>
          </div>
          <p className="mt-1 text-sm text-ink">{approval.reason}</p>
          <p className="mt-1 font-mono text-[11px] text-ink-muted">
            <Link
              href={`/invoices/${approval.invoice_id}`}
              className="text-brand hover:text-brand-deep"
            >
              {approval.invoice_id}
            </Link>
            {" · raised "}
            {dateTime(approval.created_at)}
          </p>
          {approval.forbidden_approver_ids.length > 0 && (
            <p className="mt-1 text-[11px] text-ink-muted">
              Barred by segregation of duties:{" "}
              <span className="font-mono">{approval.forbidden_approver_ids.join(", ")}</span>
            </p>
          )}
        </div>

        <Link
          href={`/invoices/${approval.invoice_id}`}
          className="shrink-0 text-xs font-medium text-brand hover:text-brand-deep"
        >
          Review the evidence →
        </Link>
      </div>

      {canApprove && (
        <div className="mt-3 flex flex-wrap items-end gap-2 border-t border-paper-line pt-3">
          <input
            value={note}
            onChange={(event) => setNote(event.target.value)}
            placeholder="Note for the audit trail"
            className={`${inputClass} max-w-md flex-1`}
            aria-label="Decision note"
          />
          <Button variant="primary" busy={busy === "approve"} onClick={() => decide(true)}>
            Approve
          </Button>
          <Button variant="danger" busy={busy === "reject"} onClick={() => decide(false)}>
            Reject
          </Button>
        </div>
      )}

      {error && (
        <div className="mt-3">
          <ErrorNote error={error} />
        </div>
      )}
    </div>
  );
}
