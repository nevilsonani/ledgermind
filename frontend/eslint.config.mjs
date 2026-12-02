// Flat config. `next lint` was removed in Next 16, so ESLint is invoked
// directly and the Next presets are composed in here. These are consumed as
// flat config arrays, not through the eslintrc compat layer -- eslint-config-next
// v16 ships flat config natively, and feeding it back through FlatCompat makes
// its config-validator recurse into the plugin objects and throw.
import next from "eslint-config-next/core-web-vitals";
import nextTypeScript from "eslint-config-next/typescript";

const config = [
  { ignores: [".next/**", "node_modules/**", "next-env.d.ts"] },
  ...next,
  ...nextTypeScript,
  {
    rules: {
      // The console renders server-controlled ids and amounts, never raw HTML,
      // so the main risk the react/no-danger family guards against does not
      // arise -- but the hook and accessibility rules are kept on, and these
      // two are raised from the preset's `warn` to `error` because an `any`
      // in the API client is how a money field silently becomes a float.
      "@typescript-eslint/no-explicit-any": "error",
      "@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_" }],
    },
  },
];

export default config;
