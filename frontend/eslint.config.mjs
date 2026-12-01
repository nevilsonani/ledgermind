// Flat config. `next lint` was removed in Next 16, so ESLint is invoked
// directly and the Next preset is composed in here instead.
import { FlatCompat } from "@eslint/eslintrc";

const compat = new FlatCompat({ baseDirectory: import.meta.dirname });

export default [
  { ignores: [".next/**", "node_modules/**", "next-env.d.ts"] },
  ...compat.extends("next/core-web-vitals", "next/typescript"),
  {
    rules: {
      // The console renders server-controlled ids and amounts, never raw HTML,
      // so the main risk this family guards against does not arise -- but the
      // hook and accessibility rules are kept on.
      "@typescript-eslint/no-explicit-any": "error",
      "@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_" }],
    },
  },
];
