"use client";

/**
 * The authenticated shell: sidebar, header, and the auth gate.
 *
 * Navigation is filtered by the caller's scopes, so an AP clerk does not see a
 * Payments link they would only get a 403 from. The counts next to Exceptions
 * and Approvals are the reason this product exists, so they are in the
 * navigation rather than buried on a page.
 */

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { api } from "@/lib/api";
import type { Dashboard } from "@/lib/types";
import { useSession } from "@/components/session";
import { Loading } from "@/components/ui";

interface NavItem {
  href: string;
  label: string;
  scope?: string;
  badge?: "exceptions" | "approvals";
}

const NAV: Array<{ group: string; items: NavItem[] }> = [
  {
    group: "Operate",
    items: [
      { href: "/", label: "Dashboard", scope: "analytics:read" },
      { href: "/invoices", label: "Invoices", scope: "invoices:read" },
      { href: "/exceptions", label: "Exceptions", scope: "invoices:read", badge: "exceptions" },
      { href: "/approvals", label: "Approvals", scope: "invoices:read", badge: "approvals" },
      { href: "/payments", label: "Payments", scope: "payments:read" },
    ],
  },
  {
    group: "Master data",
    items: [
      { href: "/vendors", label: "Vendors", scope: "vendors:read" },
      { href: "/purchase-orders", label: "Purchase orders", scope: "po:read" },
    ],
  },
  {
    group: "Intelligence",
    items: [
      { href: "/agent", label: "Copilot", scope: "agent:use" },
      { href: "/audit", label: "Audit log", scope: "audit:read" },
      { href: "/settings", label: "Settings" },
    ],
  },
];

export function AppShell({ children }: { children: React.ReactNode }) {
  const { user, loading, signOut, can } = useSession();
  const pathname = usePathname();
  const router = useRouter();
  const [counts, setCounts] = useState<{ exceptions: number; approvals: number } | null>(null);

  useEffect(() => {
    if (!loading && !user) router.replace("/login");
  }, [loading, user, router]);

  useEffect(() => {
    if (!user || !user.scopes.includes("analytics:read")) return;
    let cancelled = false;

    const load = async () => {
      try {
        const dashboard = await api.get<Dashboard>("/api/v1/dashboard");
        if (!cancelled) {
          setCounts({
            exceptions: dashboard.exceptions_count,
            approvals: dashboard.pending_approvals,
          });
        }
      } catch {
        // A failed badge fetch must not blank the navigation.
      }
    };

    void load();
    // Also on an interval and on refocus: approving from a page updates that
    // page's own data but not the shell's, and a queue badge that disagrees
    // with the queue it points at trains people to ignore it.
    const timer = window.setInterval(load, 30_000);
    window.addEventListener("focus", load);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.removeEventListener("focus", load);
    };
  }, [user, pathname]);

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <Loading label="Restoring session" />
      </div>
    );
  }
  if (!user) return null;

  return (
    <div className="flex min-h-screen bg-paper">
      <aside className="hidden w-60 shrink-0 flex-col border-r border-ink-line bg-ink lg:flex">
        <div className="px-5 py-5">
          <Link href="/" className="flex items-center gap-2">
            <span className="grid h-7 w-7 place-items-center rounded-md bg-brand text-xs font-bold text-white">
              L
            </span>
            <span className="text-sm font-semibold tracking-tight text-white">Ledgermind</span>
          </Link>
          <p className="mt-1 pl-9 text-[11px] text-ink-muted">Autonomous accounts payable</p>
        </div>

        <nav className="flex-1 space-y-5 px-3 pb-6">
          {NAV.map((section) => {
            const visible = section.items.filter((item) => !item.scope || can(item.scope));
            if (visible.length === 0) return null;
            return (
              <div key={section.group}>
                <p className="px-2 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-ink-muted/70">
                  {section.group}
                </p>
                <ul className="space-y-0.5">
                  {visible.map((item) => {
                    const active =
                      item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
                    const badge = item.badge ? counts?.[item.badge] : undefined;
                    return (
                      <li key={item.href}>
                        <Link
                          href={item.href}
                          className={`flex items-center justify-between gap-2 rounded-md px-2 py-1.5 text-sm transition ${
                            active
                              ? "bg-ink-soft font-medium text-white"
                              : "text-ink-muted hover:bg-ink-soft/60 hover:text-white"
                          }`}
                        >
                          <span>{item.label}</span>
                          {badge !== undefined && badge > 0 && (
                            <span className="rounded-full bg-state-warn/20 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-state-warnSoft">
                              {badge}
                            </span>
                          )}
                        </Link>
                      </li>
                    );
                  })}
                </ul>
              </div>
            );
          })}
        </nav>

        <div className="border-t border-ink-line px-4 py-3">
          <p className="truncate text-xs font-medium text-white">{user.display_name}</p>
          <p className="truncate text-[11px] text-ink-muted">{user.email}</p>
          <p className="mt-0.5 text-[11px] text-ink-muted">
            {user.role.replace(/_/g, " ")}
            {user.approval_limit_minor !== null && (
              <> · limit {(user.approval_limit_minor / 100).toLocaleString("en-US")}</>
            )}
          </p>
          <button
            onClick={signOut}
            className="mt-2 text-[11px] font-medium text-ink-muted underline-offset-2 hover:text-white hover:underline"
          >
            Sign out
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center justify-between gap-4 border-b border-paper-line bg-paper-card px-6 py-3 lg:hidden">
          <Link href="/" className="text-sm font-semibold text-ink">
            Ledgermind
          </Link>
          <button onClick={signOut} className="text-xs text-ink-muted hover:text-ink">
            Sign out
          </button>
        </header>
        <main className="min-w-0 flex-1 px-6 py-6">{children}</main>
      </div>
    </div>
  );
}

/** Page heading used by every screen, so titles and actions line up. */
export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description?: string;
  actions?: React.ReactNode;
}) {
  return (
    <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="text-lg font-semibold tracking-tight text-ink">{title}</h1>
        {description && <p className="mt-0.5 max-w-2xl text-sm text-ink-muted">{description}</p>}
      </div>
      {actions && <div className="flex items-center gap-2">{actions}</div>}
    </div>
  );
}
