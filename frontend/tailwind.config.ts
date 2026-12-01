import type { Config } from "tailwindcss";

/**
 * A deliberately narrow palette.
 *
 * This is a finance console: the colours that carry meaning are the status
 * colours, so everything else stays neutral. If "approved" green has to
 * compete with a brand gradient for attention, the operator loses the one
 * signal that matters.
 */
const config: Config = {
  content: ["./app/**/*.{ts,tsx}", "./components/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: {
          DEFAULT: "#0b1220",
          soft: "#111a2e",
          line: "#1e2a44",
          muted: "#6b7a99",
        },
        paper: {
          DEFAULT: "#f7f8fb",
          card: "#ffffff",
          line: "#e3e8f0",
        },
        brand: {
          DEFAULT: "#2a5bd7",
          soft: "#eaf0ff",
          deep: "#1b3a8f",
        },
        // Status colours, used consistently everywhere a status is shown.
        state: {
          clear: "#117a4a",
          clearSoft: "#e6f5ec",
          warn: "#8a5a00",
          warnSoft: "#fdf3e0",
          risk: "#a3262a",
          riskSoft: "#fdebec",
          hold: "#4a4f66",
          holdSoft: "#eef0f5",
          info: "#1b5e8f",
          infoSoft: "#e8f2fb",
        },
      },
      fontFamily: {
        sans: ["var(--font-sans)", "ui-sans-serif", "system-ui", "sans-serif"],
        // Amounts and ids are compared by eye down a column, so they are set
        // in a tabular monospace where digits line up.
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "Consolas", "monospace"],
      },
      boxShadow: {
        card: "0 1px 2px rgba(11, 18, 32, 0.04), 0 1px 3px rgba(11, 18, 32, 0.06)",
        lift: "0 8px 24px rgba(11, 18, 32, 0.10)",
      },
      borderRadius: {
        card: "10px",
      },
    },
  },
  plugins: [],
};

export default config;
