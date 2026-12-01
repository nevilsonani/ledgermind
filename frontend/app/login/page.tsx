"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";

import { ApiError, BASE_URL, api } from "@/lib/api";
import type { Readiness } from "@/lib/types";
import { useSession } from "@/components/session";
import { Button, ErrorNote, Field, inputClass } from "@/components/ui";

export default function LoginPage() {
  const { user, loading, signIn } = useSession();
  const router = useRouter();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [readiness, setReadiness] = useState<Readiness | null>(null);
  const [reachable, setReachable] = useState<boolean | null>(null);

  useEffect(() => {
    if (!loading && user) router.replace("/");
  }, [loading, user, router]);

  useEffect(() => {
    // Probing readiness before anyone types means a stopped backend or a
    // misconfigured API URL shows up as a clear message, not as a mysterious
    // failed login.
    void (async () => {
      try {
        setReadiness(await api.get<Readiness>("/ready"));
        setReachable(true);
      } catch {
        setReachable(false);
      }
    })();
  }, []);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await signIn(email.trim(), password);
      router.replace("/");
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught
          : new ApiError(0, {
              code: "unknown_error",
              message: String(caught),
              details: {},
              correlation_id: null,
            }),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen">
      {/* Left: the proposition, stated plainly. */}
      <div className="hidden w-1/2 flex-col justify-between bg-ink px-12 py-12 lg:flex">
        <div>
          <div className="flex items-center gap-2.5">
            <span className="grid h-8 w-8 place-items-center rounded-md bg-brand text-sm font-bold text-white">
              L
            </span>
            <span className="text-base font-semibold tracking-tight text-white">Ledgermind</span>
          </div>
        </div>

        <div className="max-w-md">
          <h1 className="text-2xl font-semibold leading-snug tracking-tight text-white">
            Invoices in, decisions out.
          </h1>
          <p className="mt-3 text-sm leading-relaxed text-ink-muted">
            Agents extract every field, reconcile the invoice against its purchase order and goods
            receipt, apply your spend policy, and score duplicate and fraud risk. Clean invoices
            clear on their own. The rest reach a human with the evidence already attached.
          </p>
          <dl className="mt-8 space-y-3 text-sm">
            {[
              ["Three-way match", "Price, quantity and delivery, line by line, against the PO."],
              ["Segregation of duties", "Nobody approves the invoice they entered."],
              ["Explainable decisions", "Every verdict carries its reasons and an audit record."],
            ].map(([term, detail]) => (
              <div key={term} className="flex gap-3">
                <dt className="w-40 shrink-0 font-medium text-white">{term}</dt>
                <dd className="text-ink-muted">{detail}</dd>
              </div>
            ))}
          </dl>
        </div>

        <p className="font-mono text-[11px] text-ink-muted/70">
          {readiness
            ? `api ${readiness.status} · db ${readiness.database} · ai ${readiness.ai_provider} · integrations ${readiness.integration_mode}`
            : "checking api…"}
        </p>
      </div>

      {/* Right: the form. */}
      <div className="flex w-full items-center justify-center px-6 lg:w-1/2">
        <div className="w-full max-w-sm">
          <div className="mb-7 lg:hidden">
            <span className="grid h-8 w-8 place-items-center rounded-md bg-brand text-sm font-bold text-white">
              L
            </span>
          </div>

          <h2 className="text-lg font-semibold tracking-tight text-ink">Sign in</h2>
          <p className="mt-1 text-sm text-ink-muted">Use your workspace credentials.</p>

          {reachable === false && (
            <div className="mt-5 rounded-card border border-state-warn/25 bg-state-warnSoft px-4 py-3">
              <p className="text-sm font-medium text-state-warn">The API is not reachable.</p>
              <p className="mt-1 font-mono text-xs text-state-warn/80">{BASE_URL}</p>
              <p className="mt-1.5 text-xs text-state-warn/90">
                Start the backend with <code className="font-mono">ledgermind serve</code>, or point
                <code className="font-mono"> NEXT_PUBLIC_API_BASE_URL</code> at the right host.
              </p>
            </div>
          )}

          <form onSubmit={submit} className="mt-6 space-y-4">
            <Field label="Email">
              <input
                type="email"
                required
                autoComplete="username"
                autoFocus
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                className={inputClass}
                placeholder="you@company.com"
              />
            </Field>

            <Field label="Password">
              <input
                type="password"
                required
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                className={inputClass}
                placeholder="••••••••••••"
              />
            </Field>

            {error && (
              <ErrorNote
                error={{
                  message:
                    error.status === 401
                      ? "Those credentials were not accepted."
                      : error.message,
                  code: error.code,
                  correlationId: error.correlationId,
                }}
              />
            )}

            <Button type="submit" variant="primary" busy={busy} className="w-full">
              Sign in
            </Button>
          </form>

          <p className="mt-6 text-xs leading-relaxed text-ink-muted">
            Sessions are token-based and held in this tab only. Repeated failed attempts are rate
            limited per address.
          </p>
        </div>
      </div>
    </div>
  );
}
