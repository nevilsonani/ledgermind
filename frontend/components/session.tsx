"use client";

/**
 * Session context.
 *
 * The console mirrors the server's authorisation model rather than inventing
 * its own: it asks `/auth/me` for the caller's effective scopes and hides what
 * they cannot do. That is purely so the UI does not offer dead ends -- the
 * server re-checks every scope, so a hidden button is a courtesy, never a
 * control.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";

import { api, clearTokens, getAccessToken, setTokens } from "@/lib/api";
import type { TokenResponse, WhoAmI } from "@/lib/types";

interface SessionValue {
  user: WhoAmI | null;
  loading: boolean;
  signIn: (email: string, password: string) => Promise<void>;
  signOut: () => void;
  can: (scope: string) => boolean;
  refresh: () => Promise<void>;
}

const SessionContext = createContext<SessionValue | null>(null);

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<WhoAmI | null>(null);
  const [loading, setLoading] = useState(true);
  const router = useRouter();

  const load = useCallback(async () => {
    if (!getAccessToken()) {
      setUser(null);
      setLoading(false);
      return;
    }
    try {
      setUser(await api.get<WhoAmI>("/api/v1/auth/me"));
    } catch {
      clearTokens();
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  // Resolving the caller on mount is deliberately not `load()`: that one also
  // serves the `refresh` callback, where setting state synchronously is fine. In
  // an effect it is not, so this path always goes through a promise -- the
  // no-token case resolves to `null` instead of short-circuiting -- and the
  // provider therefore commits once, in a settled order, rather than rendering
  // an interim state nobody asked for.
  useEffect(() => {
    let cancelled = false;

    void (async () => {
      try {
        // Without a token nobody is signed in and `/auth/me` would only 401.
        const whoami = await (getAccessToken()
          ? api.get<WhoAmI>("/api/v1/auth/me")
          : Promise.resolve(null));
        if (!cancelled) setUser(whoami);
      } catch {
        clearTokens();
        if (!cancelled) setUser(null);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const signIn = useCallback(
    async (email: string, password: string) => {
      const tokens = await api.anonymousPost<TokenResponse>("/api/v1/auth/login", {
        email,
        password,
      });
      setTokens(tokens);
      setUser(await api.get<WhoAmI>("/api/v1/auth/me"));
    },
    [],
  );

  const signOut = useCallback(() => {
    clearTokens();
    setUser(null);
    router.push("/login");
  }, [router]);

  const can = useCallback(
    (scope: string) => Boolean(user?.scopes.includes(scope)),
    [user],
  );

  const value = useMemo<SessionValue>(
    () => ({ user, loading, signIn, signOut, can, refresh: load }),
    [user, loading, signIn, signOut, can, load],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession must be used inside a SessionProvider");
  return value;
}
