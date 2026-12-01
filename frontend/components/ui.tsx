/**
 * The console's primitives.
 *
 * One file, because the whole visual language is small on purpose: a card, a
 * status pill, a table, a stat, and the three states every async view needs
 * (loading, empty, error). Consistency here is what lets an operator scan an
 * exception queue without re-reading the layout each time.
 */

import type { ReactNode } from "react";

type Tone = "clear" | "warn" | "risk" | "hold" | "info" | "brand";

const TONE_CLASSES: Record<Tone, string> = {
  clear: "bg-state-clearSoft text-state-clear ring-state-clear/20",
  warn: "bg-state-warnSoft text-state-warn ring-state-warn/20",
  risk: "bg-state-riskSoft text-state-risk ring-state-risk/20",
  hold: "bg-state-holdSoft text-state-hold ring-state-hold/20",
  info: "bg-state-infoSoft text-state-info ring-state-info/20",
  brand: "bg-brand-soft text-brand-deep ring-brand/20",
};

export function Pill({
  children,
  tone = "hold",
  title,
}: {
  children: ReactNode;
  tone?: Tone;
  title?: string;
}) {
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset ${TONE_CLASSES[tone]}`}
    >
      {children}
    </span>
  );
}

export function Card({
  title,
  description,
  actions,
  children,
  className = "",
}: {
  title?: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section
      className={`rounded-card border border-paper-line bg-paper-card shadow-card ${className}`}
    >
      {(title || actions) && (
        <header className="flex items-start justify-between gap-4 border-b border-paper-line px-5 py-3.5">
          <div className="min-w-0">
            {title && <h2 className="text-sm font-semibold text-ink">{title}</h2>}
            {description && <p className="mt-0.5 text-xs text-ink-muted">{description}</p>}
          </div>
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className="px-5 py-4">{children}</div>
    </section>
  );
}

export function Stat({
  label,
  value,
  sub,
  tone,
  hint,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: Tone;
  hint?: string;
}) {
  return (
    <div
      className="rounded-card border border-paper-line bg-paper-card px-4 py-3.5 shadow-card"
      title={hint}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium uppercase tracking-wide text-ink-muted">{label}</span>
        {tone && <span className={`h-1.5 w-1.5 rounded-full ${TONE_CLASSES[tone].split(" ")[0]}`} />}
      </div>
      <div className="mt-1.5 font-mono text-xl font-semibold tabular-nums text-ink">{value}</div>
      {sub && <div className="mt-0.5 text-xs text-ink-muted">{sub}</div>}
    </div>
  );
}

export function Button({
  children,
  onClick,
  variant = "secondary",
  disabled,
  busy,
  type = "button",
  title,
  className = "",
}: {
  children: ReactNode;
  onClick?: () => void;
  variant?: "primary" | "secondary" | "danger" | "ghost";
  disabled?: boolean;
  busy?: boolean;
  type?: "button" | "submit";
  title?: string;
  className?: string;
}) {
  const base =
    "inline-flex items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition disabled:cursor-not-allowed disabled:opacity-50";
  const variants = {
    primary: "bg-brand text-white hover:bg-brand-deep",
    secondary: "border border-paper-line bg-paper-card text-ink hover:bg-paper",
    danger: "border border-state-risk/30 bg-state-riskSoft text-state-risk hover:bg-state-risk/15",
    ghost: "text-ink-muted hover:bg-paper hover:text-ink",
  } as const;
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled || busy}
      title={title}
      className={`${base} ${variants[variant]} ${className}`}
    >
      {busy && (
        <span className="h-3 w-3 animate-spin rounded-full border-2 border-current border-t-transparent" />
      )}
      {children}
    </button>
  );
}

export function Table({
  head,
  children,
}: {
  head: ReactNode[];
  children: ReactNode;
}) {
  return (
    <div className="-mx-5 overflow-x-auto">
      <table className="w-full min-w-full border-collapse text-sm">
        <thead>
          <tr className="border-b border-paper-line">
            {head.map((cell, index) => (
              <th
                key={index}
                className="px-5 py-2 text-left text-xs font-semibold uppercase tracking-wide text-ink-muted"
              >
                {cell}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-paper-line">{children}</tbody>
      </table>
    </div>
  );
}

export function Td({
  children,
  mono,
  className = "",
}: {
  children: ReactNode;
  mono?: boolean;
  className?: string;
}) {
  return (
    <td className={`px-5 py-2.5 align-top ${mono ? "font-mono tabular-nums" : ""} ${className}`}>
      {children}
    </td>
  );
}

export function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs font-medium text-ink-muted">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-xs text-ink-muted">{hint}</span>}
    </label>
  );
}

export const inputClass =
  "w-full rounded-md border border-paper-line bg-paper-card px-3 py-1.5 text-sm text-ink " +
  "outline-none transition placeholder:text-ink-muted/60 focus:border-brand focus:ring-2 focus:ring-brand/20";

export function Loading({ label = "Loading" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 py-8 text-sm text-ink-muted">
      <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-ink-muted/40 border-t-ink-muted" />
      {label}…
    </div>
  );
}

export function Empty({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="py-10 text-center">
      <p className="text-sm font-medium text-ink">{title}</p>
      {hint && <p className="mx-auto mt-1 max-w-md text-xs text-ink-muted">{hint}</p>}
    </div>
  );
}

/**
 * The error surface.
 *
 * It shows the server's own message and the correlation id, because that id is
 * the one thing that turns "it broke" into a request an operator can actually
 * look up in the logs.
 */
export function ErrorNote({
  error,
  onRetry,
}: {
  error: { message: string; code?: string; correlationId?: string | null } | null;
  onRetry?: () => void;
}) {
  if (!error) return null;
  return (
    <div className="rounded-card border border-state-risk/25 bg-state-riskSoft px-4 py-3">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-state-risk">{error.message}</p>
          <p className="mt-0.5 font-mono text-xs text-state-risk/70">
            {error.code ?? "error"}
            {error.correlationId ? ` · ${error.correlationId}` : ""}
          </p>
        </div>
        {onRetry && (
          <Button variant="secondary" onClick={onRetry} className="shrink-0">
            Retry
          </Button>
        )}
      </div>
    </div>
  );
}

export function Banner({
  tone = "info",
  title,
  children,
}: {
  tone?: Tone;
  title: string;
  children?: ReactNode;
}) {
  return (
    <div className={`rounded-card px-4 py-3 ring-1 ring-inset ${TONE_CLASSES[tone]}`}>
      <p className="text-sm font-medium">{title}</p>
      {children && <div className="mt-1 text-xs opacity-90">{children}</div>}
    </div>
  );
}

/** A labelled value, for the detail panes. */
export function Detail({
  label,
  children,
  mono,
}: {
  label: string;
  children: ReactNode;
  mono?: boolean;
}) {
  return (
    <div>
      <dt className="text-xs font-medium uppercase tracking-wide text-ink-muted">{label}</dt>
      <dd className={`mt-0.5 text-sm text-ink ${mono ? "font-mono tabular-nums" : ""}`}>
        {children}
      </dd>
    </div>
  );
}

/** A confidence meter. Reads at a glance; the number is still there. */
export function Meter({ value, tone }: { value: number; tone: Tone }) {
  const pct = Math.max(0, Math.min(100, Math.round(value * 100)));
  return (
    <span className="inline-flex items-center gap-2">
      <span className="h-1.5 w-16 overflow-hidden rounded-full bg-paper-line">
        <span
          className={`block h-full rounded-full ${TONE_CLASSES[tone].split(" ")[0]}`}
          style={{ width: `${pct}%` }}
        />
      </span>
      <span className="font-mono text-xs tabular-nums text-ink-muted">{pct}%</span>
    </span>
  );
}

export type { Tone };
