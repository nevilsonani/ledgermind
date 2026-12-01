"use client";

/**
 * The audit log.
 *
 * Append-only, tenant-scoped, and readable only with `audit:read`. The reason
 * it is a first-class screen rather than a debug view: in AP, the question
 * "who approved this, and what did they see?" is asked months later, by
 * someone external, and the answer has to be retrievable in seconds.
 */

import { useState } from "react";
import Link from "next/link";

import { api } from "@/lib/api";
import { dateTime, humanise } from "@/lib/format";
import { useResource } from "@/lib/use-resource";
import type { AuditEvent, Page } from "@/lib/types";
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

const PAGE_SIZE = 50;

/** The actions worth one-click filters: the ones an auditor asks about. */
const QUICK_FILTERS = [
  "",
  "invoice.auto_approved",
  "invoice.approve",
  "invoice.override_approve",
  "invoice.rejected_duplicate",
  "payment.schedule",
  "vendor.update_bank",
  "vendor.bank_reveal",
];

function toneFor(action: string) {
  if (action.includes("override") || action.includes("bank")) return "warn" as const;
  if (action.includes("reject") || action.includes("blocked")) return "risk" as const;
  if (action.includes("approve") || action.includes("settle")) return "clear" as const;
  if (action.startsWith("payment")) return "info" as const;
  return "hold" as const;
}

export default function AuditPage() {
  const [action, setAction] = useState("");
  const [resourceId, setResourceId] = useState("");
  const [resourceQuery, setResourceQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [expanded, setExpanded] = useState<string | null>(null);

  const events = useResource<Page<AuditEvent>>(
    (signal) =>
      api.get<Page<AuditEvent>>(
        "/api/v1/audit",
        {
          action: action || undefined,
          resource_id: resourceQuery || undefined,
          limit: PAGE_SIZE,
          offset,
        },
        signal,
      ),
    [action, resourceQuery, offset],
  );

  const items = events.data?.items ?? [];

  return (
    <>
      <PageHeader
        title="Audit log"
        description="Every action, human and automated, with the correlation id that ties it to a request."
      />

      <Card
        title="Events"
        description={items.length > 0 ? `${items.length} shown` : undefined}
        actions={
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setOffset(0);
              setResourceQuery(resourceId.trim());
            }}
            className="flex items-center gap-2"
          >
            <input
              value={resourceId}
              onChange={(event) => setResourceId(event.target.value)}
              placeholder="Resource id (inv_…, ven_…)"
              className={`${inputClass} w-56 font-mono`}
              aria-label="Filter by resource id"
            />
            <Button type="submit" variant="secondary">
              Filter
            </Button>
          </form>
        }
      >
        <div className="mb-3 flex flex-wrap gap-1.5">
          {QUICK_FILTERS.map((value) => (
            <button
              key={value || "all"}
              onClick={() => {
                setOffset(0);
                setAction(value);
              }}
              className={`rounded-full px-2.5 py-1 font-mono text-[11px] transition ${
                action === value
                  ? "bg-ink text-white"
                  : "bg-paper text-ink-muted hover:bg-paper-line hover:text-ink"
              }`}
            >
              {value || "all actions"}
            </button>
          ))}
        </div>

        {events.initial ? (
          <Loading />
        ) : events.error ? (
          <ErrorNote error={events.error} onRetry={events.reload} />
        ) : items.length === 0 ? (
          <Empty
            title="No events match"
            hint={action || resourceQuery ? "Clear the filters to see everything." : undefined}
          />
        ) : (
          <>
            <Table head={["When", "Action", "Actor", "Resource", "Summary", ""]}>
              {items.map((event) => (
                <>
                  <tr key={event.id} className="hover:bg-paper/60">
                    <Td mono className="whitespace-nowrap text-ink-muted">
                      {dateTime(event.created_at)}
                    </Td>
                    <Td>
                      <Pill tone={toneFor(event.action)}>{event.action}</Pill>
                    </Td>
                    <Td mono className="text-xs">
                      <div>{event.actor_id ?? "—"}</div>
                      <div className="mt-0.5 text-[11px] text-ink-muted">
                        {event.actor_kind ?? "system"}
                      </div>
                    </Td>
                    <Td mono className="text-xs">
                      {event.resource_type === "invoice" && event.resource_id ? (
                        <Link
                          href={`/invoices/${event.resource_id}`}
                          className="text-brand hover:text-brand-deep"
                        >
                          {event.resource_id.slice(0, 16)}
                        </Link>
                      ) : (
                        <span className="text-ink-muted">
                          {event.resource_id?.slice(0, 16) ?? "—"}
                        </span>
                      )}
                      <div className="mt-0.5 text-[11px] text-ink-muted">
                        {event.resource_type ?? ""}
                      </div>
                    </Td>
                    <Td className="max-w-[20rem] text-xs text-ink-muted">
                      {event.summary || "—"}
                    </Td>
                    <Td>
                      {Object.keys(event.detail ?? {}).length > 0 && (
                        <Button
                          variant="ghost"
                          onClick={() => setExpanded(expanded === event.id ? null : event.id)}
                        >
                          {expanded === event.id ? "Hide" : "Detail"}
                        </Button>
                      )}
                    </Td>
                  </tr>
                  {expanded === event.id && (
                    <tr key={`${event.id}-detail`} className="bg-paper">
                      <Td className="px-5 py-3" mono>
                        <span className="text-[11px] text-ink-muted">correlation</span>
                      </Td>
                      <td colSpan={5} className="px-5 py-3">
                        <p className="font-mono text-[11px] text-ink-muted">
                          {event.correlation_id ?? "—"}
                        </p>
                        <pre className="mt-2 max-h-56 overflow-auto rounded bg-ink p-3 font-mono text-[11px] leading-relaxed text-paper">
                          {JSON.stringify(event.detail, null, 2)}
                        </pre>
                        <p className="mt-1.5 text-[11px] text-ink-muted">
                          Secrets and bank details are scrubbed before the row is written, not
                          filtered on read — so they are never in this table to begin with.
                        </p>
                      </td>
                    </tr>
                  )}
                </>
              ))}
            </Table>

            {(offset > 0 || events.data!.has_more) && (
              <div className="mt-3 flex items-center justify-between border-t border-paper-line pt-3">
                <Button
                  variant="secondary"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  ← Newer
                </Button>
                <span className="font-mono text-xs text-ink-muted">
                  {offset + 1}–{offset + items.length}
                </span>
                <Button
                  variant="secondary"
                  disabled={!events.data!.has_more}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  Older →
                </Button>
              </div>
            )}
          </>
        )}
      </Card>
    </>
  );
}
