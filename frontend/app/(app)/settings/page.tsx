"use client";

/**
 * Settings: identity, team, API keys, integrations, and the worker.
 *
 * The integrations panel is the one that matters most, and it is deliberately
 * blunt: a connector shows as connected only after a live call with real
 * credentials succeeded. "Not configured" and "sandbox" are stated plainly,
 * because a green tick that means nothing is worse than no tick at all.
 */

import { useState } from "react";

import { BASE_URL, api } from "@/lib/api";
import { dateTime, humanise } from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type {
  ApiKeyOut,
  IntegrationStatus,
  MintedApiKey,
  Readiness,
  TickResponse,
  UserOut,
  VerifyIntegrationResponse,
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
  Pill,
  Table,
  Td,
  inputClass,
} from "@/components/ui";

export default function SettingsPage() {
  const { user, can } = useSession();

  const readiness = useResource<Readiness>((signal) =>
    api.get<Readiness>("/ready", undefined, signal),
  );

  return (
    <>
      <PageHeader title="Settings" description="Who you are, who else is here, and what is wired up." />

      <div className="grid gap-5 xl:grid-cols-2">
        <Card title="Your access" description="Mirrors exactly what the server enforces">
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3">
            <Detail label="Name">{user?.display_name}</Detail>
            <Detail label="Email">{user?.email ?? "—"}</Detail>
            <Detail label="Role">
              <Pill tone="brand">{humanise(user?.role ?? "")}</Pill>
            </Detail>
            <Detail label="Approval limit" mono>
              {user?.approval_limit_minor !== null && user?.approval_limit_minor !== undefined
                ? (user.approval_limit_minor / 100).toLocaleString("en-US", {
                    minimumFractionDigits: 2,
                  })
                : "role default"}
            </Detail>
            <Detail label="Workspace" mono>
              <span className="text-xs">{user?.tenant_id}</span>
            </Detail>
            <Detail label="Credential">{humanise(user?.kind ?? "")}</Detail>
          </dl>
          <div className="mt-4 border-t border-paper-line pt-4">
            <p className="mb-2 text-xs font-medium text-ink-muted">
              Effective scopes ({user?.scopes.length ?? 0})
            </p>
            <div className="flex flex-wrap gap-1">
              {user?.scopes.map((scope) => (
                <span
                  key={scope}
                  className="rounded bg-paper px-1.5 py-0.5 font-mono text-[11px] text-ink-muted"
                >
                  {scope}
                </span>
              ))}
            </div>
          </div>
        </Card>

        <Card title="Deployment" description="What this instance is actually running">
          {readiness.initial ? (
            <Loading />
          ) : readiness.error ? (
            <ErrorNote error={readiness.error} onRetry={readiness.reload} />
          ) : (
            <>
              <dl className="grid grid-cols-2 gap-x-4 gap-y-3">
                <Detail label="API">
                  <Pill tone={readiness.data!.status === "ok" ? "clear" : "warn"}>
                    {readiness.data!.status}
                  </Pill>
                </Detail>
                <Detail label="Database">
                  <Pill tone={readiness.data!.database === "ok" ? "clear" : "risk"}>
                    {readiness.data!.database}
                  </Pill>
                </Detail>
                <Detail label="AI provider">
                  <Pill tone={readiness.data!.ai_provider === "offline" ? "hold" : "info"}>
                    {readiness.data!.ai_provider}
                  </Pill>
                </Detail>
                <Detail label="Integrations">
                  <Pill tone={readiness.data!.integration_mode === "live" ? "info" : "hold"}>
                    {readiness.data!.integration_mode}
                  </Pill>
                </Detail>
                <Detail label="API base" mono>
                  <span className="break-all text-xs">{BASE_URL}</span>
                </Detail>
              </dl>

              {readiness.data!.ai_provider === "offline" && (
                <div className="mt-4">
                  <Banner tone="hold" title="Running the offline AI provider.">
                    Extraction and the copilot are rules-based and deterministic, and they decline
                    rather than invent a value. No API key is needed. Setting a model provider adds
                    a cross-check on top — it never becomes the sole authority on an amount.
                  </Banner>
                </div>
              )}

              {readiness.data!.problems.length > 0 && (
                <div className="mt-4">
                  <Banner tone="warn" title="Configuration warnings">
                    <ul className="list-inside list-disc space-y-0.5">
                      {readiness.data!.problems.map((problem, index) => (
                        <li key={index}>{problem}</li>
                      ))}
                    </ul>
                  </Banner>
                </div>
              )}
            </>
          )}
        </Card>

        {can("integrations:read") && <Integrations canManage={can("integrations:manage")} />}
        {can("org:read") && <Team canInvite={can("users:manage")} />}
        {can("apikeys:manage") && <ApiKeys />}
        {can("org:write") && <Worker />}
      </div>
    </>
  );
}

function Integrations({ canManage }: { canManage: boolean }) {
  const integrations = useResource<IntegrationStatus[]>((signal) =>
    api.get<IntegrationStatus[]>("/api/v1/integrations", undefined, signal),
  );
  const [results, setResults] = useState<Record<string, VerifyIntegrationResponse>>({});
  const { busy, error, run } = useAction();

  const VERIFIABLE = new Set(["slack", "accounting"]);

  return (
    <Card
      title="Integrations"
      description="Honest status: connected means a live call with real credentials succeeded."
    >
      {integrations.initial ? (
        <Loading />
      ) : integrations.error ? (
        <ErrorNote error={integrations.error} onRetry={integrations.reload} />
      ) : (
        <div className="space-y-2.5">
          {integrations.data!.map((integration) => {
            const result = results[integration.kind];
            return (
              <div
                key={integration.kind}
                className="rounded-md border border-paper-line bg-paper px-3 py-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <p className="text-sm font-medium text-ink">{humanise(integration.kind)}</p>
                    <div className="mt-1 flex flex-wrap items-center gap-1.5">
                      <Pill tone={integration.configured ? "clear" : "hold"}>
                        {integration.configured ? "credentials present" : "not configured"}
                      </Pill>
                      <Pill tone={integration.signing_secret_set ? "clear" : "warn"}>
                        {integration.signing_secret_set ? "signing secret set" : "unsigned"}
                      </Pill>
                      <Pill tone={integration.mode === "live" ? "info" : "hold"}>
                        {integration.mode}
                      </Pill>
                    </div>
                  </div>

                  {canManage && VERIFIABLE.has(integration.kind) && (
                    <Button
                      variant="secondary"
                      busy={busy === integration.kind}
                      onClick={() =>
                        void run(integration.kind, async () => {
                          const response = await api.post<VerifyIntegrationResponse>(
                            `/api/v1/integrations/${integration.kind}/verify`,
                          );
                          setResults((previous) => ({
                            ...previous,
                            [integration.kind]: response,
                          }));
                        })
                      }
                      title="Makes a real call with the configured credentials"
                    >
                      Verify
                    </Button>
                  )}
                </div>

                {result && (
                  <p
                    className={`mt-2 text-xs ${
                      result.ok ? "text-state-clear" : "text-state-warn"
                    }`}
                  >
                    {result.ok ? "Verified — a live call succeeded." : result.detail}
                  </p>
                )}
              </div>
            );
          })}
          <ErrorNote error={error} />
          <p className="pt-1 text-[11px] leading-relaxed text-ink-muted">
            Inbound webhooks (email intake, Slack buttons) are rejected unless they carry a valid
            HMAC signature over the raw body and a fresh timestamp. With no signing secret set, those
            endpoints refuse every request rather than accepting unsigned input.
          </p>
        </div>
      )}
    </Card>
  );
}

function Team({ canInvite }: { canInvite: boolean }) {
  const users = useResource<UserOut[]>((signal) =>
    api.get<UserOut[]>("/api/v1/auth/users", undefined, signal),
  );
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({
    email: "",
    password: "",
    role: "ap_clerk",
    display_name: "",
  });
  const { busy, error, run } = useAction();

  return (
    <Card
      title="Team"
      description="Separating entry from approval is what makes segregation of duties possible."
      actions={
        canInvite && (
          <Button variant="ghost" onClick={() => setOpen((o) => !o)}>
            {open ? "Cancel" : "Add a member"}
          </Button>
        )
      }
    >
      {open && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void run(
              "invite",
              () => api.post<UserOut>("/api/v1/auth/users", form),
              () => {
                setOpen(false);
                setForm({ email: "", password: "", role: "ap_clerk", display_name: "" });
                users.reload();
              },
            );
          }}
          className="mb-4 grid gap-3 border-b border-paper-line pb-4 sm:grid-cols-2"
        >
          <Field label="Email">
            <input
              type="email"
              required
              value={form.email}
              onChange={(event) => setForm({ ...form, email: event.target.value })}
              className={inputClass}
            />
          </Field>
          <Field label="Display name">
            <input
              value={form.display_name}
              onChange={(event) => setForm({ ...form, display_name: event.target.value })}
              className={inputClass}
            />
          </Field>
          <Field label="Password" hint="At least 12 characters.">
            <input
              type="password"
              required
              minLength={12}
              value={form.password}
              onChange={(event) => setForm({ ...form, password: event.target.value })}
              className={inputClass}
            />
          </Field>
          <Field label="Role" hint="You cannot grant a role above your own.">
            <select
              value={form.role}
              onChange={(event) => setForm({ ...form, role: event.target.value })}
              className={inputClass}
            >
              {["ap_clerk", "approver", "ap_manager", "controller", "auditor", "viewer", "admin"].map(
                (role) => (
                  <option key={role} value={role}>
                    {humanise(role)}
                  </option>
                ),
              )}
            </select>
          </Field>
          <div className="sm:col-span-2">
            <ErrorNote error={error} />
          </div>
          <div className="sm:col-span-2">
            <Button type="submit" variant="primary" busy={busy === "invite"}>
              Add member
            </Button>
          </div>
        </form>
      )}

      {users.initial ? (
        <Loading />
      ) : users.error ? (
        <ErrorNote error={users.error} onRetry={users.reload} />
      ) : (
        <Table head={["Member", "Role", "Limit", "Last seen"]}>
          {users.data!.map((member) => (
            <tr key={member.id}>
              <Td>
                <div className="font-medium text-ink">{member.display_name}</div>
                <div className="mt-0.5 text-[11px] text-ink-muted">{member.email}</div>
              </Td>
              <Td>
                <Pill tone={member.is_active ? "brand" : "hold"}>{humanise(member.role)}</Pill>
              </Td>
              <Td mono className="text-ink-muted">
                {member.approval_limit !== null
                  ? (member.approval_limit / 100).toLocaleString("en-US")
                  : "—"}
              </Td>
              <Td mono className="whitespace-nowrap text-ink-muted">
                {dateTime(member.last_login_at)}
              </Td>
            </tr>
          ))}
        </Table>
      )}
    </Card>
  );
}

function ApiKeys() {
  const keys = useResource<ApiKeyOut[]>((signal) =>
    api.get<ApiKeyOut[]>("/api/v1/auth/api-keys", undefined, signal),
  );
  const [name, setName] = useState("");
  const [role, setRole] = useState("viewer");
  const [minted, setMinted] = useState<MintedApiKey | null>(null);
  const { busy, error, run } = useAction();

  return (
    <Card
      title="API keys"
      description="For service integrations. A key can never outrank the account that minted it."
    >
      {minted && (
        <div className="mb-4">
          <Banner tone="warn" title="Copy this now — it is not shown again.">
            <p className="mt-1 break-all font-mono text-xs">{minted.secret}</p>
            <p className="mt-1.5">
              Send it as <code className="font-mono">X-API-Key</code>. Only a hash is stored, so it
              cannot be recovered.
            </p>
          </Banner>
        </div>
      )}

      <form
        onSubmit={(event) => {
          event.preventDefault();
          void run(
            "mint",
            async () => {
              setMinted(
                await api.post<MintedApiKey>("/api/v1/auth/api-keys", { name, role }),
              );
            },
            () => {
              setName("");
              keys.reload();
            },
          );
        }}
        className="mb-4 flex flex-wrap items-end gap-2 border-b border-paper-line pb-4"
      >
        <Field label="Name">
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            required
            minLength={2}
            placeholder="nightly-import"
            className={`${inputClass} w-48`}
          />
        </Field>
        <Field label="Role">
          <select
            value={role}
            onChange={(event) => setRole(event.target.value)}
            className={`${inputClass} w-40`}
          >
            {["viewer", "ap_clerk", "approver", "ap_manager", "controller"].map((value) => (
              <option key={value} value={value}>
                {humanise(value)}
              </option>
            ))}
          </select>
        </Field>
        <Button type="submit" variant="primary" busy={busy === "mint"}>
          Mint key
        </Button>
      </form>

      <ErrorNote error={error} />

      {keys.initial ? (
        <Loading />
      ) : keys.error ? (
        <ErrorNote error={keys.error} onRetry={keys.reload} />
      ) : keys.data!.length === 0 ? (
        <Empty title="No API keys" hint="Mint one for an integration that needs to call the API." />
      ) : (
        <Table head={["Name", "Prefix", "Role", "Last used", ""]}>
          {keys.data!.map((key) => (
            <tr key={key.id} className={key.revoked_at ? "opacity-50" : undefined}>
              <Td>{key.name}</Td>
              <Td mono className="text-xs">
                {key.prefix}
              </Td>
              <Td>
                <Pill tone={key.revoked_at ? "hold" : "brand"}>{humanise(key.role)}</Pill>
              </Td>
              <Td mono className="whitespace-nowrap text-ink-muted">
                {dateTime(key.last_used_at)}
              </Td>
              <Td>
                {key.revoked_at ? (
                  <span className="text-[11px] text-ink-muted">revoked</span>
                ) : (
                  <RevokeKey keyId={key.id} onDone={keys.reload} />
                )}
              </Td>
            </tr>
          ))}
        </Table>
      )}
    </Card>
  );
}

function RevokeKey({ keyId, onDone }: { keyId: string; onDone: () => void }) {
  const { busy, run } = useAction();
  return (
    <Button
      variant="ghost"
      busy={busy === "revoke"}
      onClick={() =>
        void run("revoke", () => api.delete(`/api/v1/auth/api-keys/${keyId}`), onDone)
      }
    >
      Revoke
    </Button>
  );
}

function Worker() {
  const [report, setReport] = useState<TickResponse | null>(null);
  const { busy, error, run } = useAction();

  return (
    <Card
      title="Background queue"
      description="Production runs a dedicated worker. This drains the queue once, for an operator."
    >
      <Button
        variant="secondary"
        busy={busy === "tick"}
        onClick={() =>
          void run("tick", async () => {
            setReport(await api.post<TickResponse>("/api/v1/jobs/tick?batch=50"));
          })
        }
      >
        Drain the queue now
      </Button>

      <ErrorNote error={error} />

      {report && (
        <dl className="mt-4 grid grid-cols-4 gap-3">
          {(
            [
              ["Claimed", report.claimed],
              ["Succeeded", report.succeeded],
              ["Failed", report.failed],
              ["Reclaimed", report.reclaimed],
            ] as const
          ).map(([label, value]) => (
            <div key={label}>
              <dt className="text-[11px] uppercase tracking-wide text-ink-muted">{label}</dt>
              <dd className="font-mono text-lg tabular-nums text-ink">{value}</dd>
            </div>
          ))}
        </dl>
      )}

      <p className="mt-3 text-[11px] leading-relaxed text-ink-muted">
        Jobs are leased, not locked: a worker that dies mid-job has its lease expire and another
        picks the work up. A job that keeps failing is dead-lettered rather than retried forever.
      </p>
    </Card>
  );
}
