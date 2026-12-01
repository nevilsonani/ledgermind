"use client";

/**
 * Purchase orders and goods receipts.
 *
 * This is the data the three-way match reconciles against, and the reason it
 * works is that the commitment and the delivery are recorded here, by
 * different people, *before* the invoice arrives. Each line shows ordered,
 * received and billed quantities side by side, which is where over-billing
 * becomes visible at a glance.
 */

import { useState } from "react";

import { api } from "@/lib/api";
import { date, humanise, money } from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type { GoodsReceipt, Page, PurchaseOrder, Vendor } from "@/lib/types";
import { useSession } from "@/components/session";
import { PageHeader } from "@/components/shell";
import {
  Button,
  Card,
  Detail,
  Empty,
  ErrorNote,
  Field,
  Loading,
  Pill,
  Table,
  Td,
  inputClass,
} from "@/components/ui";

export default function PurchaseOrdersPage() {
  const { can } = useSession();
  const [creating, setCreating] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);

  const orders = useResource<Page<PurchaseOrder>>((signal) =>
    api.get<Page<PurchaseOrder>>("/api/v1/purchase-orders", { limit: 100 }, signal),
  );
  const vendors = useResource<Page<Vendor>>((signal) =>
    api.get<Page<Vendor>>("/api/v1/vendors", { limit: 200 }, signal),
  );

  const items = orders.data?.items ?? [];
  const vendorName = (id: string) =>
    vendors.data?.items.find((vendor) => vendor.id === id)?.name ?? id.slice(0, 14);

  return (
    <>
      <PageHeader
        title="Purchase orders"
        description="What was committed, and what arrived — the two things an invoice is checked against."
        actions={
          can("po:write") && (
            <Button variant="primary" onClick={() => setCreating((open) => !open)}>
              {creating ? "Close" : "Raise a PO"}
            </Button>
          )
        }
      />

      {creating && (
        <div className="mb-5">
          <CreatePurchaseOrder
            vendors={vendors.data?.items ?? []}
            onDone={() => {
              setCreating(false);
              orders.reload();
            }}
          />
        </div>
      )}

      <Card title="Open and closed orders" description={`${items.length} purchase order(s)`}>
        {orders.initial ? (
          <Loading />
        ) : orders.error ? (
          <ErrorNote error={orders.error} onRetry={orders.reload} />
        ) : items.length === 0 ? (
          <Empty
            title="No purchase orders"
            hint="Without a PO an invoice can only be matched two-way, or not at all."
          />
        ) : (
          <Table head={["PO", "Vendor", "Total", "Status", "Receipt", "Ordered", ""]}>
            {items.map((po) => (
              <tr key={po.id} className="hover:bg-paper/60">
                <Td mono className="font-medium">
                  {po.po_number}
                </Td>
                <Td className="max-w-[14rem] truncate">{vendorName(po.vendor_id)}</Td>
                <Td mono>{money(po.total)}</Td>
                <Td>
                  <Pill
                    tone={
                      po.status === "open"
                        ? "info"
                        : po.status === "closed" || po.status === "fully_billed"
                          ? "clear"
                          : "hold"
                    }
                  >
                    {humanise(po.status)}
                  </Pill>
                </Td>
                <Td>
                  <Pill tone={po.requires_receipt ? "hold" : "info"}>
                    {po.requires_receipt ? "three-way" : "two-way"}
                  </Pill>
                </Td>
                <Td mono className="whitespace-nowrap text-ink-muted">
                  {date(po.ordered_date)}
                </Td>
                <Td>
                  <Button
                    variant="ghost"
                    onClick={() => setOpenId(openId === po.id ? null : po.id)}
                  >
                    {openId === po.id ? "Close" : "Lines"}
                  </Button>
                </Td>
              </tr>
            ))}
          </Table>
        )}
      </Card>

      {openId && (
        <div className="mt-5">
          <PurchaseOrderDetail
            po={items.find((po) => po.id === openId)!}
            vendorName={vendorName}
            onDone={orders.reload}
          />
        </div>
      )}
    </>
  );
}

function PurchaseOrderDetail({
  po,
  vendorName,
  onDone,
}: {
  po: PurchaseOrder;
  vendorName: (id: string) => string;
  onDone: () => void;
}) {
  const { can } = useSession();
  const receipts = useResource<GoodsReceipt[]>(
    (signal) => api.get<GoodsReceipt[]>(`/api/v1/purchase-orders/${po.id}/receipts`, undefined, signal),
    [po.id],
  );

  return (
    <div className="grid gap-5 xl:grid-cols-3">
      <Card
        title={`${po.po_number} lines`}
        description={`${vendorName(po.vendor_id)} · ${money(po.total)}`}
        className="xl:col-span-2"
      >
        <Table
          head={["#", "Description", "SKU", "Ordered", "Received", "Billed", "Open", "Unit price"]}
        >
          {po.lines.map((line) => {
            // Billed above received is the signal a receipt exists to catch.
            const overBilled = line.billed_quantity > line.received_quantity;
            return (
              <tr key={line.line_no} className={overBilled ? "bg-state-warnSoft/50" : undefined}>
                <Td mono className="text-ink-muted">
                  {line.line_no}
                </Td>
                <Td>{line.description}</Td>
                <Td mono className="text-ink-muted">
                  {line.sku ?? "—"}
                </Td>
                <Td mono>{line.quantity}</Td>
                <Td mono className={overBilled ? "text-state-warn" : undefined}>
                  {line.received_quantity}
                </Td>
                <Td mono>{line.billed_quantity}</Td>
                <Td mono className="text-ink-muted">
                  {line.open_quantity}
                </Td>
                <Td mono>{money(line.unit_price)}</Td>
              </tr>
            );
          })}
        </Table>
      </Card>

      <div className="space-y-5">
        <Card title="Order">
          <dl className="space-y-3">
            <Detail label="Currency" mono>
              {po.currency}
            </Detail>
            <Detail label="Buyer" mono>
              {po.buyer_id ?? "—"}
            </Detail>
            <Detail label="Match type">
              {po.requires_receipt
                ? "Three-way — a receipt is required"
                : "Two-way — services, nothing to receive"}
            </Detail>
          </dl>
        </Card>

        <Card title="Deliveries" description="Receipts recorded against this order">
          {receipts.initial ? (
            <Loading />
          ) : receipts.error ? (
            <ErrorNote error={receipts.error} onRetry={receipts.reload} />
          ) : receipts.data!.length === 0 ? (
            <Empty
              title="Nothing received yet"
              hint={
                po.requires_receipt
                  ? "An invoice against this PO will raise a not-received exception."
                  : "This order needs no receipt."
              }
            />
          ) : (
            <ul className="space-y-2.5">
              {receipts.data!.map((receipt) => (
                <li key={receipt.id} className="text-sm">
                  <p className="font-mono text-ink">{receipt.receipt_number}</p>
                  <ul className="mt-0.5 space-y-0.5">
                    {receipt.lines.map((line, index) => (
                      <li key={index} className="font-mono text-[11px] text-ink-muted">
                        line {line.po_line_no}: {line.quantity_received} on{" "}
                        {date(line.received_date)}
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
          )}
        </Card>

        {can("po:write") && po.requires_receipt && (
          <RecordReceipt
            po={po}
            onDone={() => {
              receipts.reload();
              onDone();
            }}
          />
        )}
      </div>
    </div>
  );
}

function RecordReceipt({ po, onDone }: { po: PurchaseOrder; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [receiptNumber, setReceiptNumber] = useState("");
  const [quantities, setQuantities] = useState<Record<number, string>>({});
  const { busy, error, run } = useAction();

  return (
    <Card
      title="Record a delivery"
      description="Receipts are what let the match verify the goods actually arrived."
      actions={
        <Button variant="ghost" onClick={() => setOpen((o) => !o)}>
          {open ? "Cancel" : "Receive"}
        </Button>
      }
    >
      {!open ? (
        <p className="text-xs text-ink-muted">
          A line that is not on the order is refused — accepting it would let the match reconcile an
          invoice against goods nobody ordered.
        </p>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const lines = Object.entries(quantities)
              .filter(([, value]) => Number(value) > 0)
              .map(([lineNo, value]) => ({
                po_line_no: Number(lineNo),
                quantity_received: Number(value),
              }));
            void run(
              "receive",
              () =>
                api.post<GoodsReceipt>(`/api/v1/purchase-orders/${po.id}/receipts`, {
                  receipt_number: receiptNumber,
                  lines,
                }),
              () => {
                setOpen(false);
                setReceiptNumber("");
                setQuantities({});
                onDone();
              },
            );
          }}
          className="space-y-3"
        >
          <Field label="Receipt number">
            <input
              value={receiptNumber}
              onChange={(event) => setReceiptNumber(event.target.value)}
              required
              placeholder="GR-0001"
              className={`${inputClass} font-mono`}
            />
          </Field>
          {po.lines.map((line) => (
            <Field
              key={line.line_no}
              label={`Line ${line.line_no} — ${line.description}`}
              hint={`Ordered ${line.quantity}, already received ${line.received_quantity}`}
            >
              <input
                type="number"
                min={0}
                step="any"
                value={quantities[line.line_no] ?? ""}
                onChange={(event) =>
                  setQuantities({ ...quantities, [line.line_no]: event.target.value })
                }
                placeholder="0"
                className={`${inputClass} font-mono`}
              />
            </Field>
          ))}
          <ErrorNote error={error} />
          <Button type="submit" variant="primary" busy={busy === "receive"}>
            Record receipt
          </Button>
        </form>
      )}
    </Card>
  );
}

function CreatePurchaseOrder({
  vendors,
  onDone,
}: {
  vendors: Vendor[];
  onDone: () => void;
}) {
  const [form, setForm] = useState({
    po_number: "",
    vendor_id: "",
    requires_receipt: true,
  });
  const [lines, setLines] = useState([{ description: "", sku: "", quantity: "", unit_price: "" }]);
  const { busy, error, run } = useAction();

  return (
    <Card title="Raise a purchase order" description="The commitment an invoice will be checked against.">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void run(
            "create",
            () =>
              api.post<PurchaseOrder>("/api/v1/purchase-orders", {
                po_number: form.po_number,
                vendor_id: form.vendor_id,
                requires_receipt: form.requires_receipt,
                lines: lines
                  .filter((line) => line.description && line.quantity && line.unit_price)
                  .map((line) => ({
                    description: line.description,
                    sku: line.sku || undefined,
                    quantity: Number(line.quantity),
                    unit_price: line.unit_price,
                  })),
              }),
            onDone,
          );
        }}
        className="space-y-4"
      >
        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="PO number">
            <input
              value={form.po_number}
              onChange={(event) => setForm({ ...form, po_number: event.target.value })}
              required
              placeholder="PO-0001"
              className={`${inputClass} font-mono`}
            />
          </Field>
          <Field label="Vendor">
            <select
              value={form.vendor_id}
              onChange={(event) => setForm({ ...form, vendor_id: event.target.value })}
              required
              className={inputClass}
            >
              <option value="">Choose a vendor…</option>
              {vendors.map((vendor) => (
                <option key={vendor.id} value={vendor.id}>
                  {vendor.name}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Match type" hint="Services have nothing to receive.">
            <select
              value={form.requires_receipt ? "three" : "two"}
              onChange={(event) =>
                setForm({ ...form, requires_receipt: event.target.value === "three" })
              }
              className={inputClass}
            >
              <option value="three">Three-way (goods)</option>
              <option value="two">Two-way (services)</option>
            </select>
          </Field>
        </div>

        <div className="space-y-2">
          <p className="text-xs font-medium text-ink-muted">Lines</p>
          {lines.map((line, index) => (
            <div key={index} className="grid gap-2 sm:grid-cols-[2fr_1fr_1fr_1fr]">
              <input
                value={line.description}
                onChange={(event) => {
                  const next = [...lines];
                  next[index] = { ...line, description: event.target.value };
                  setLines(next);
                }}
                placeholder="Description"
                className={inputClass}
              />
              <input
                value={line.sku}
                onChange={(event) => {
                  const next = [...lines];
                  next[index] = { ...line, sku: event.target.value };
                  setLines(next);
                }}
                placeholder="SKU"
                className={`${inputClass} font-mono`}
              />
              <input
                value={line.quantity}
                onChange={(event) => {
                  const next = [...lines];
                  next[index] = { ...line, quantity: event.target.value };
                  setLines(next);
                }}
                placeholder="Qty"
                inputMode="decimal"
                className={`${inputClass} font-mono`}
              />
              <input
                value={line.unit_price}
                onChange={(event) => {
                  const next = [...lines];
                  next[index] = { ...line, unit_price: event.target.value };
                  setLines(next);
                }}
                placeholder="Unit price"
                inputMode="decimal"
                className={`${inputClass} font-mono`}
              />
            </div>
          ))}
          <Button
            variant="ghost"
            onClick={() =>
              setLines([...lines, { description: "", sku: "", quantity: "", unit_price: "" }])
            }
          >
            + Add a line
          </Button>
        </div>

        <ErrorNote error={error} />
        <Button type="submit" variant="primary" busy={busy === "create"}>
          Raise the order
        </Button>
      </form>
    </Card>
  );
}
