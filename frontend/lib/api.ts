/**
 * The single place the console talks to the API.
 *
 * Three decisions worth knowing about:
 *
 * 1. **Tokens live in `sessionStorage`, not a cookie.** The API is stateless
 *    and token-based, so there is nothing for a browser to attach
 *    automatically -- which removes CSRF as a category rather than mitigating
 *    it. `sessionStorage` over `localStorage` means closing the tab ends the
 *    session.
 * 2. **One error type.** Every failure becomes an `ApiError` carrying the
 *    server's stable `code` and `correlation_id`, so a screen can branch on
 *    the code and a user can quote one string to support.
 * 3. **Refresh is transparent and happens once.** A 401 triggers a single
 *    refresh-and-retry; if that fails the session is cleared. Retrying more
 *    than once risks an infinite loop against a genuinely expired session.
 */

import type { ApiErrorBody, TokenResponse } from "./types";

const BASE_URL = (process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000").replace(
  /\/+$/,
  "",
);

const ACCESS_KEY = "ledgermind.access";
const REFRESH_KEY = "ledgermind.refresh";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;
  readonly correlationId: string | null;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = "ApiError";
    this.status = status;
    this.code = body.code;
    this.details = body.details ?? {};
    this.correlationId = body.correlation_id ?? null;
  }

  /** True when the user could plausibly fix this themselves. */
  get isUserFixable(): boolean {
    return this.status >= 400 && this.status < 500 && this.status !== 401;
  }
}

// -- token storage ---------------------------------------------------------- //
function store(): Storage | null {
  if (typeof window === "undefined") return null;
  try {
    return window.sessionStorage;
  } catch {
    return null; // private browsing with storage disabled
  }
}

export function getAccessToken(): string | null {
  return store()?.getItem(ACCESS_KEY) ?? null;
}

export function setTokens(tokens: TokenResponse): void {
  const s = store();
  if (!s) return;
  s.setItem(ACCESS_KEY, tokens.access_token);
  s.setItem(REFRESH_KEY, tokens.refresh_token);
}

export function clearTokens(): void {
  const s = store();
  if (!s) return;
  s.removeItem(ACCESS_KEY);
  s.removeItem(REFRESH_KEY);
}

export function isSignedIn(): boolean {
  return getAccessToken() !== null;
}

// -- request ---------------------------------------------------------------- //
interface RequestOptions {
  method?: string;
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
  idempotencyKey?: string;
  anonymous?: boolean;
  signal?: AbortSignal;
}

function buildUrl(path: string, query?: RequestOptions["query"]): string {
  const url = new URL(`${BASE_URL}${path}`);
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null && value !== "") {
      url.searchParams.set(key, String(value));
    }
  }
  return url.toString();
}

async function toError(response: Response): Promise<ApiError> {
  let body: ApiErrorBody = {
    code: "unknown_error",
    message: `${response.status} ${response.statusText}`,
    details: {},
    correlation_id: response.headers.get("X-Correlation-ID"),
  };
  try {
    const parsed = (await response.json()) as { error?: ApiErrorBody };
    if (parsed?.error) {
      body = { ...parsed.error, correlation_id: parsed.error.correlation_id ?? body.correlation_id };
    }
  } catch {
    // A non-JSON body (a proxy error page, say) keeps the fallback above.
  }
  return new ApiError(response.status, body);
}

async function refreshSession(): Promise<boolean> {
  const refresh = store()?.getItem(REFRESH_KEY);
  if (!refresh) return false;
  try {
    const response = await fetch(buildUrl("/api/v1/auth/refresh"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refresh }),
    });
    if (!response.ok) return false;
    setTokens((await response.json()) as TokenResponse);
    return true;
  } catch {
    return false;
  }
}

async function send<T>(path: string, options: RequestOptions, retrying = false): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  if (!options.anonymous) {
    const token = getAccessToken();
    if (token) headers.Authorization = `Bearer ${token}`;
  }

  let response: Response;
  try {
    response = await fetch(buildUrl(path, options.query), {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      cache: "no-store",
    });
  } catch (cause) {
    // Distinguish "the server said no" from "we never reached the server":
    // the second is almost always a wrong API URL or a stopped backend, and
    // saying so saves a long debugging detour.
    throw new ApiError(0, {
      code: "network_error",
      message: `Could not reach the API at ${BASE_URL}. Is the backend running?`,
      details: { cause: String(cause) },
      correlation_id: null,
    });
  }

  if (response.status === 401 && !options.anonymous && !retrying) {
    if (await refreshSession()) return send<T>(path, options, true);
    clearTokens();
  }

  if (!response.ok) throw await toError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export const api = {
  get: <T>(path: string, query?: RequestOptions["query"], signal?: AbortSignal) =>
    send<T>(path, { query, signal }),
  post: <T>(path: string, body?: unknown, extra?: Partial<RequestOptions>) =>
    send<T>(path, { method: "POST", body, ...extra }),
  patch: <T>(path: string, body?: unknown) => send<T>(path, { method: "PATCH", body }),
  put: <T>(path: string, body?: unknown) => send<T>(path, { method: "PUT", body }),
  delete: <T>(path: string) => send<T>(path, { method: "DELETE" }),
  anonymousPost: <T>(path: string, body?: unknown) =>
    send<T>(path, { method: "POST", body, anonymous: true }),
};

export { BASE_URL };
