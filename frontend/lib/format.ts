/**
 * Presentation helpers.
 *
 * Money formatting takes integer minor units, never a float. The console
 * never reconstructs an amount by dividing -- it either renders the
 * server-supplied `display` string or formats the integer with an explicit
 * exponent, so a JPY amount is not silently divided by 100.
 */

import type { InvoiceStatus, Money } from "./types";

const MINOR_EXPONENT: Record<string, number> = {
  JPY: 0,
  KRW: 0,
  BHD: 3,
  KWD: 3,
  OMR: 3,
};

function exponentFor(currency: string): number {
  return MINOR_EXPONENT[currency.toUpperCase()] ?? 2;
}

/** Format integer minor units for display. */
export function formatMinor(minor: number, currency = "USD"): string {
  const exponent = exponentFor(currency);
  const sign = minor < 0 ? "-" : "";
  const absolute = Math.abs(minor);
  const divisor = 10 ** exponent;
  const whole = Math.trunc(absolute / divisor);
  const fraction = absolute % divisor;
  const grouped = whole.toLocaleString("en-US");
  const decimals = exponent === 0 ? "" : `.${String(fraction).padStart(exponent, "0")}`;
  return `${sign}${grouped}${decimals}`;
}

export function money(amount: Money | null | undefined, options?: { withCurrency?: boolean }): string {
  if (!amount) return "—";
  const formatted = formatMinor(amount.minor, amount.currency);
  return options?.withCurrency === false ? formatted : `${formatted} ${amount.currency}`;
}

export function minorWithCurrency(minor: number, currency: string): string {
  return `${formatMinor(minor, currency)} ${currency}`;
}

export function percent(ratio: number, digits = 0): string {
  return `${(ratio * 100).toFixed(digits)}%`;
}

export function date(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" });
}

export function dateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("en-GB", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function relative(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const seconds = Math.round((Date.now() - parsed.getTime()) / 1000);
  if (seconds < 60) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return date(value);
}

/** Turn a machine code into something a person reads: `price_over_tolerance`. */
export function humanise(code: string): string {
  return code
    .replace(/[_.]/g, " ")
    .replace(/\b([a-z])/g, (m) => m.toUpperCase())
    .replace(/\bPo\b/g, "PO")
    .replace(/\bGl\b/g, "GL")
    .replace(/\bAp\b/g, "AP")
    .replace(/\bAi\b/g, "AI");
}

type Tone = "clear" | "warn" | "risk" | "hold" | "info";

/**
 * Status to tone, the one mapping the whole console shares.
 *
 * Deliberately conservative: only genuinely finished-and-fine states are
 * green. "Scheduled" is money that has not left yet, so it reads as
 * in-progress rather than done.
 */
export function invoiceTone(status: InvoiceStatus | string): Tone {
  switch (status) {
    case "approved":
    case "paid":
      return "clear";
    case "exception":
    case "needs_review":
      return "warn";
    case "rejected":
    case "void":
      return "risk";
    case "scheduled":
    case "pending_approval":
      return "info";
    default:
      return "hold";
  }
}

export function vendorTone(status: string): Tone {
  switch (status) {
    case "active":
      return "clear";
    case "on_hold":
      return "warn";
    case "blocked":
      return "risk";
    default:
      return "hold";
  }
}

export function paymentTone(status: string): Tone {
  switch (status) {
    case "settled":
      return "clear";
    case "failed":
    case "returned":
      return "risk";
    case "submitted":
    case "scheduled":
      return "info";
    default:
      return "hold";
  }
}

/** Risk codes are not equal: a confirmed duplicate is not a weekend upload. */
export function riskTone(code: string): Tone {
  switch (code) {
    case "exact_duplicate":
    case "vendor_bank_changed":
      return "risk";
    case "fuzzy_duplicate":
    case "new_vendor_large_payment":
    case "inactive_vendor":
      return "warn";
    case "weekend_submission":
      return "info";
    default:
      return "hold";
  }
}

export function confidenceTone(confidence: number): Tone {
  if (confidence >= 0.9) return "clear";
  if (confidence >= 0.8) return "info";
  if (confidence >= 0.5) return "warn";
  return "risk";
}
