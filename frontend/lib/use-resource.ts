"use client";

/**
 * The one data-fetching hook the console uses.
 *
 * Every screen needs the same four states -- loading, loaded, empty, failed --
 * and the same ability to reload after an action. Writing that per page is how
 * screens end up handling errors three different ways.
 *
 * In-flight requests are aborted when the dependencies change or the component
 * unmounts, so navigating away mid-load cannot leave a stale response to
 * overwrite fresh state.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "./api";

export interface Resource<T> {
  data: T | null;
  loading: boolean;
  error: ApiError | null;
  reload: () => void;
  /** True on the very first load only, so a refresh does not blank the screen. */
  initial: boolean;
}

export function useResource<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  deps: ReadonlyArray<unknown> = [],
): Resource<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [nonce, setNonce] = useState(0);
  const seen = useRef(false);

  // The fetcher is usually an inline arrow, so keeping it in a ref stops it
  // from re-triggering the effect on every render.
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    setLoading(true);

    void (async () => {
      try {
        const result = await fetcherRef.current(controller.signal);
        if (!cancelled) {
          setData(result);
          setError(null);
        }
      } catch (caught) {
        if (cancelled || controller.signal.aborted) return;
        setError(
          caught instanceof ApiError
            ? caught
            : new ApiError(0, {
                code: "unknown_error",
                message: caught instanceof Error ? caught.message : String(caught),
                details: {},
                correlation_id: null,
              }),
        );
      } finally {
        if (!cancelled) {
          setLoading(false);
          seen.current = true;
        }
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce]);

  const reload = useCallback(() => setNonce((n) => n + 1), []);

  return { data, loading, error, reload, initial: loading && !seen.current };
}

/** For buttons that perform one action and then refresh a view. */
export function useAction() {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);

  const run = useCallback(
    async (key: string, operation: () => Promise<unknown>, onDone?: () => void) => {
      setBusy(key);
      setError(null);
      try {
        await operation();
        onDone?.();
      } catch (caught) {
        setError(
          caught instanceof ApiError
            ? caught
            : new ApiError(0, {
                code: "unknown_error",
                message: caught instanceof Error ? caught.message : String(caught),
                details: {},
                correlation_id: null,
              }),
        );
      } finally {
        setBusy(null);
      }
    },
    [],
  );

  return { busy, error, run, clearError: () => setError(null) };
}
