import { AppShell } from "@/components/shell";

/**
 * Everything in this route group is behind authentication.
 *
 * Grouping it under one layout means the auth gate and the navigation exist in
 * exactly one place -- a new page cannot forget to be protected.
 */
export default function AuthenticatedLayout({ children }: { children: React.ReactNode }) {
  return <AppShell>{children}</AppShell>;
}
