import type { Metadata } from "next";

import "./globals.css";
import { SessionProvider } from "@/components/session";

export const metadata: Metadata = {
  title: "Ledgermind — Autonomous Accounts Payable",
  description:
    "Invoices in, decisions out. AI agents extract, match, score risk and route only the exceptions to a human.",
  robots: { index: false, follow: false },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <SessionProvider>{children}</SessionProvider>
      </body>
    </html>
  );
}
