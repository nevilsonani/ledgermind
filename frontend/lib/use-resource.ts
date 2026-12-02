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
 *
 * `loading` is *derived*, not stored: each request has an identity (its
 * dependencies plus a reload counter) and the hook is loading whenever the
 * settled result is not the one the current render is asking for. Storing it
 * instead would mean setting state from inside the effect, which costs an extra
 * render pass on every dependency change and shows a frame of stale data as
 * "loaded".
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

/** Everything a completed request produced, tagged with which request it was. */
interface Settled<T> {
  key: string;
  data: T | null;
  error: ApiError | null;
}

function asApiError(caught: unknown): ApiError {
  if (caught instanceof ApiError) return caught;
  return new ApiError(0, {
    code: "unknown_error",
    message: caught instanceof Error ? caught.message : String(caught),
    details: {},
    correlation_id: null,
  });
}

export function useResource<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  deps: ReadonlyArray<unknown> = [],
): Resource<T> {
  const [settled, setSettled] = useState<Settled<T> | null>(null);
  const [nonce, setNonce] = useState(0);

  // Request identity. Every call site passes primitives -- ids, filter strings,
  // page offsets -- so serialising them is both stable and cheap.
  const key = JSON.stringify([deps, nonce]);

  // The fetcher is usually an inline arrow, so keeping it in a ref stops it from
  // re-triggering the effect on every render. The ref is written in an effect
  // rather than during render; effects run in declaration order, so this one has
  // already published the current closure by the time the fetch below runs.
  const fetcherRef = useRef(fetcher);
  useEffect(() => {
    fetcherRef.current = fetcher;
  });

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;

    void (async () => {
      try {
        const result = await fetcherRef.current(controller.signal);
        if (!cancelled) setSettled({ key, data: result, error: null });
      } catch (caught) {
        if (cancelled || controller.signal.aborted) return;
        // Keep whatever was on screen: a failed refresh should show the error
        // beside the last good data, not wipe the table.
        setSettled((prev) => ({ key, data: prev?.data ?? null, error: asApiError(caught) }));
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [key]);

  const reload = useCallback(() => setNonce((n) => n + 1), []);

  return {
    data: settled?.data ?? null,
    loading: settled?.key !== key,
    error: settled?.key === key ? settled.error : null,
    reload,
    initial: settled === null,
  };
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
        setError(asApiError(caught));
      } finally {
        setBusy(null);
      }
    },
    [],
  );

  return { busy, error, run, clearError: () => setError(null) };
}
