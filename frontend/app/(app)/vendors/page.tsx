"use client";

/**
 * Vendor master data, with the bank-change control front and centre.
 *
 * A vendor whose bank details changed and have not been re-verified is the
 * single most dangerous record in an AP system, so those vendors are pulled to
 * the top of the page rather than being a status badge in a long table.
 */

import { useState } from "react";

import { api } from "@/lib/api";
import { dateTime, humanise, vendorTone } from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type { Page, RevealedBank, Vendor } from "@/lib/types";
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
  Pill,
  Table,
  Td,
  inputClass,
} from "@/components/ui";

export default function VendorsPage() {
  const { can } = useSession();
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [creating, setCreating] = useState(false);
  const [selected, setSelected] = useState<Vendor | null>(null);

  const vendors = useResource<Page<Vendor>>(
    (signal) =>
      api.get<Page<Vendor>>("/api/v1/vendors", { search: query || undefined, limit: 100 }, signal),
    [query],
  );

  const items = vendors.data?.items ?? [];
  const atRisk = items.filter((vendor) => vendor.recently_changed_bank);
  const reload = () => {
    vendors.reload();
    setSelected(null);
  };

  return (
    <>
      <PageHeader
        title="Vendors"
        description="Who you pay, on what terms, and to which account."
        actions={
          can("vendors:write") && (
            <Button variant="primary" onClick={() => setCreating((open) => !open)}>
              {creating ? "Close" : "Add a vendor"}
            </Button>
          )
        }
      />

      {creating && (
        <div className="mb-5">
          <CreateVendor
            onDone={() => {
              setCreating(false);
              reload();
            }}
          />
        </div>
      )}

      {atRisk.length > 0 && (
        <div className="mb-5">
          <Card
            title="Bank details changed, not yet verified"
            description="Payments to these vendors are blocked until a second person signs the change off."
          >
            <div className="space-y-2">
              {atRisk.map((vendor) => (
                <div
                  key={vendor.id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-state-warn/25 bg-state-warnSoft px-3 py-2.5"
                >
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium text-ink">{vendor.name}</p>
                    <p className="mt-0.5 font-mono text-[11px] text-state-warn">
                      now ending {vendor.bank?.last4 ?? "????"}
                      {vendor.bank_change_history.at(-1)?.old_last4 && (
                        <> · was {vendor.bank_change_history.at(-1)!.old_last4}</>
                      )}
                      {" · changed by "}
                      {vendor.bank_change_history.at(-1)?.changed_by ?? "unknown"}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Pill tone="warn">{humanise(vendor.status)}</Pill>
                    {can("vendors:write") && <VerifyBank vendor={vendor} onDone={reload} />}
                  </div>
                </div>
              ))}
            </div>
          </Card>
        </div>
      )}

      <Card
        title="Vendor master"
        description={`${items.length} vendor(s)`}
        actions={
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setQuery(search.trim());
            }}
            className="flex items-center gap-2"
          >
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Vendor name"
              className={`${inputClass} w-48`}
              aria-label="Search vendors"
            />
            <Button type="submit" variant="secondary">
              Search
            </Button>
          </form>
        }
      >
        {vendors.initial ? (
          <Loading />
        ) : vendors.error ? (
          <ErrorNote error={vendors.error} onRetry={vendors.reload} />
        ) : items.length === 0 ? (
          <Empty
            title={query ? "No vendor matches that" : "No vendors yet"}
            hint={query ? undefined : "Add one, or let an invoice create the match candidate."}
          />
        ) : (
          <Table head={["Vendor", "Status", "Bank", "Terms", "Discount", "Updated", ""]}>
            {items.map((vendor) => (
              <tr key={vendor.id} className="hover:bg-paper/60">
                <Td>
                  <div className="font-medium text-ink">{vendor.name}</div>
                  {vendor.email && (
                    <div className="mt-0.5 text-[11px] text-ink-muted">{vendor.email}</div>
                  )}
                </Td>
                <Td>
                  <Pill tone={vendorTone(vendor.status)}>{humanise(vendor.status)}</Pill>
                  {!vendor.payable && (
                    <div className="mt-0.5 text-[11px] text-state-warn">not payable</div>
                  )}
                </Td>
                <Td mono>
                  {vendor.bank ? (
                    <>
                      ••••{vendor.bank.last4}
                      <div className="mt-0.5 text-[11px] text-ink-muted">
                        {vendor.bank.currency} · {vendor.bank.country}
                      </div>
                    </>
                  ) : (
                    <span className="text-state-warn">none on file</span>
                  )}
                </Td>
                <Td mono>Net {vendor.payment_terms_days}</Td>
                <Td mono className="text-ink-muted">
                  {vendor.early_pay_discount_pct > 0
                    ? `${vendor.early_pay_discount_pct}/${vendor.early_pay_discount_days}`
                    : "—"}
                </Td>
                <Td mono className="whitespace-nowrap text-ink-muted">
                  {dateTime(vendor.updated_at)}
                </Td>
                <Td>
                  <Button
                    variant="ghost"
                    onClick={() => setSelected(selected?.id === vendor.id ? null : vendor)}
                  >
                    {selected?.id === vendor.id ? "Close" : "Details"}
                  </Button>
                </Td>
              </tr>
            ))}
          </Table>
        )}
      </Card>

      {selected && (
        <div className="mt-5">
          <VendorDetail vendor={selected} onDone={reload} />
        </div>
      )}
    </>
  );
}

function VendorDetail({ vendor, onDone }: { vendor: Vendor; onDone: () => void }) {
  const { can } = useSession();
  const [revealed, setRevealed] = useState<string | null>(null);
  const { busy, error, run } = useAction();

  return (
    <div className="grid gap-5 lg:grid-cols-2">
      <Card title={vendor.name} description={vendor.normalized_name}>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-3">
          <Detail label="Status">
            <Pill tone={vendorTone(vendor.status)}>{humanise(vendor.status)}</Pill>
          </Detail>
          <Detail label="Risk">
            <Pill tone={vendor.risk === "low" ? "clear" : "warn"}>{humanise(vendor.risk)}</Pill>
          </Detail>
          <Detail label="Currency" mono>
            {vendor.default_currency}
          </Detail>
          <Detail label="Default GL" mono>
            {vendor.default_gl_code ?? "—"}
          </Detail>
          <Detail label="Terms" mono>
            Net {vendor.payment_terms_days}
          </Detail>
          <Detail label="Account fingerprint" mono>
            <span className="break-all text-[11px]">
              {vendor.bank ? `${vendor.bank.fingerprint.slice(0, 16)}…` : "—"}
            </span>
          </Detail>
        </dl>

        {can("vendors:bank_read") && vendor.bank && (
          <div className="mt-4 border-t border-paper-line pt-4">
            {revealed ? (
              <>
                <p className="font-mono text-sm text-ink">{revealed}</p>
                <p className="mt-1 text-[11px] text-ink-muted">
                  This read was recorded against your account in the audit log.
                </p>
              </>
            ) : (
              <Button
                variant="secondary"
                busy={busy === "reveal"}
                onClick={() =>
                  void run("reveal", async () => {
                    const response = await api.get<RevealedBank>(
                      `/api/v1/vendors/${vendor.id}/bank/reveal`,
                    );
                    setRevealed(response.details ?? "none on file");
                  })
                }
                title="Decrypts the stored details. The access is audited."
              >
                Reveal bank details
              </Button>
            )}
            <ErrorNote error={error} />
          </div>
        )}
      </Card>

      <div className="space-y-5">
        <Card
          title="Bank change history"
          description="Every change, who made it, and whether anyone verified it"
        >
          {vendor.bank_change_history.length === 0 ? (
            <Empty
              title="No changes recorded"
              hint="Details entered during onboarding are not a change, so they are not listed here."
            />
          ) : (
            <ol className="space-y-3">
              {[...vendor.bank_change_history].reverse().map((change, index) => (
                <li key={index} className="flex gap-3">
                  <span
                    className={`mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${
                      change.verified ? "bg-state-clear" : "bg-state-warn"
                    }`}
                  />
                  <div>
                    <p className="font-mono text-sm text-ink">
                      {change.old_last4 ? `••••${change.old_last4} → ` : ""}••••{change.new_last4}
                    </p>
                    <p className="mt-0.5 text-[11px] text-ink-muted">
                      {dateTime(change.at)} · by {change.changed_by}
                    </p>
                    <p className="mt-0.5 text-[11px]">
                      {change.verified ? (
                        <span className="text-state-clear">verified by {change.verified_by}</span>
                      ) : (
                        <span className="text-state-warn">not verified — payments blocked</span>
                      )}
                    </p>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </Card>

        {can("vendors:write") && <ChangeBank vendor={vendor} onDone={onDone} />}
      </div>
    </div>
  );
}

function ChangeBank({ vendor, onDone }: { vendor: Vendor; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ account_number: "", routing_number: "" });
  const { busy, error, run } = useAction();

  return (
    <Card
      title="Change bank details"
      description="A real change puts the vendor on hold until someone else verifies it."
      actions={
        <Button variant="ghost" onClick={() => setOpen((o) => !o)}>
          {open ? "Cancel" : "Change"}
        </Button>
      }
    >
      {!open ? (
        <Banner tone="warn" title="This is the highest-risk write in the system.">
          Redirecting a real vendor&apos;s payments to a new account is the most expensive AP fraud
          per incident, so the change is four-eyes: you cannot verify your own.
        </Banner>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void run(
              "change",
              () => api.put<Vendor>(`/api/v1/vendors/${vendor.id}/bank`, form),
              () => {
                setOpen(false);
                setForm({ account_number: "", routing_number: "" });
                onDone();
              },
            );
          }}
          className="space-y-3"
        >
          <Field label="Account number">
            <input
              value={form.account_number}
              onChange={(event) => setForm({ ...form, account_number: event.target.value })}
              required
              minLength={4}
              className={`${inputClass} font-mono`}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Routing number"
            hint="Stored encrypted. Only the last four digits are ever returned by the API."
          >
            <input
              value={form.routing_number}
              onChange={(event) => setForm({ ...form, routing_number: event.target.value })}
              required
              minLength={4}
              className={`${inputClass} font-mono`}
              autoComplete="off"
            />
          </Field>
          <ErrorNote error={error} />
          <Button type="submit" variant="danger" busy={busy === "change"}>
            Change and place on hold
          </Button>
        </form>
      )}
    </Card>
  );
}

function VerifyBank({ vendor, onDone }: { vendor: Vendor; onDone: () => void }) {
  const { busy, error, run } = useAction();
  return (
    <>
      <Button
        variant="secondary"
        busy={busy === "verify"}
        onClick={() =>
          void run(
            "verify",
            () => api.post<Vendor>(`/api/v1/vendors/${vendor.id}/bank/verify`),
            onDone,
          )
        }
        title="Releases the hold. You cannot verify a change you made yourself."
      >
        Verify
      </Button>
      {error && (
        <span className="text-[11px] text-state-risk" title={error.message}>
          {error.code === "conflict" ? "someone else must verify" : error.message}
        </span>
      )}
    </>
  );
}

function CreateVendor({ onDone }: { onDone: () => void }) {
  const [form, setForm] = useState({
    name: "",
    email: "",
    payment_terms_days: 30,
    default_gl_code: "",
    early_pay_discount_pct: 0,
    early_pay_discount_days: 0,
    account_number: "",
    routing_number: "",
  });
  const { busy, error, run } = useAction();

  return (
    <Card
      title="Add a vendor"
      description="A near-duplicate name is refused: two records for one supplier split spend and let the same invoice be paid twice."
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void run(
            "create",
            () =>
              api.post<Vendor>("/api/v1/vendors", {
                name: form.name,
                email: form.email || undefined,
                payment_terms_days: form.payment_terms_days,
                default_gl_code: form.default_gl_code || undefined,
                early_pay_discount_pct: form.early_pay_discount_pct,
                early_pay_discount_days: form.early_pay_discount_days,
                account_number: form.account_number || undefined,
                routing_number: form.routing_number || undefined,
              }),
            onDone,
          );
        }}
        className="grid gap-3 sm:grid-cols-2"
      >
        <Field label="Name">
          <input
            value={form.name}
            onChange={(event) => setForm({ ...form, name: event.target.value })}
            required
            minLength={2}
            className={inputClass}
          />
        </Field>
        <Field label="Email">
          <input
            type="email"
            value={form.email}
            onChange={(event) => setForm({ ...form, email: event.target.value })}
            className={inputClass}
          />
        </Field>
        <Field label="Payment terms (days)">
          <input
            type="number"
            min={0}
            max={365}
            value={form.payment_terms_days}
            onChange={(event) =>
              setForm({ ...form, payment_terms_days: Number(event.target.value) })
            }
            className={`${inputClass} font-mono`}
          />
        </Field>
        <Field label="Default GL code">
          <input
            value={form.default_gl_code}
            onChange={(event) => setForm({ ...form, default_gl_code: event.target.value })}
            className={`${inputClass} font-mono`}
          />
        </Field>
        <Field label="Early-pay discount %" hint="The 2 in 2/10 net 30.">
          <input
            type="number"
            min={0}
            max={50}
            step="0.1"
            value={form.early_pay_discount_pct}
            onChange={(event) =>
              setForm({ ...form, early_pay_discount_pct: Number(event.target.value) })
            }
            className={`${inputClass} font-mono`}
          />
        </Field>
        <Field label="Discount window (days)" hint="The 10 in 2/10 net 30.">
          <input
            type="number"
            min={0}
            max={180}
            value={form.early_pay_discount_days}
            onChange={(event) =>
              setForm({ ...form, early_pay_discount_days: Number(event.target.value) })
            }
            className={`${inputClass} font-mono`}
          />
        </Field>
        <Field label="Account number" hint="Optional. Encrypted before it reaches the disk.">
          <input
            value={form.account_number}
            onChange={(event) => setForm({ ...form, account_number: event.target.value })}
            className={`${inputClass} font-mono`}
            autoComplete="off"
          />
        </Field>
        <Field label="Routing number">
          <input
            value={form.routing_number}
            onChange={(event) => setForm({ ...form, routing_number: event.target.value })}
            className={`${inputClass} font-mono`}
            autoComplete="off"
          />
        </Field>

        <div className="sm:col-span-2">
          <ErrorNote error={error} />
        </div>
        <div className="sm:col-span-2">
          <Button type="submit" variant="primary" busy={busy === "create"}>
            Create vendor
          </Button>
        </div>
      </form>
    </Card>
  );
}
