import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, enableBearerAuth, getAuthToken, setAuthToken, setCsrfToken } from "../api";
import type { User, Wallet } from "../types";
import { usdcBalance } from "./format";
import { useInterval } from "./hooks";

interface AuthState {
  user: User | null;
  loading: boolean;
  /** The operator role: runs settlements and sees the whole ledger. */
  isAdmin: boolean;
  wallet: Wallet | null;
  /** USDC balance of the account wallet on the payment chain (string decimal; null when it could not be read) */
  balance: string | null;
  login: (username: string, password: string) => Promise<User>;
  signup: (username: string, password: string, displayName?: string) => Promise<User>;
  logout: () => Promise<void>;
  refreshWallet: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const userRef = useRef<User | null>(null);

  useEffect(() => {
    userRef.current = user;
  }, [user]);

  const refreshWallet = useCallback(async () => {
    if (!userRef.current) return;
    try {
      const res = await api.wallet();
      setWallet(res.wallet);
    } catch {
      // wallet is optional decoration in the header
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        let res = await api.me();
        if (!res.user && getAuthToken()) {
          // Cookie missing (e.g. cleared); try the stored token.
          res = await api.me({ bearer: true });
          if (res.user) enableBearerAuth();
          else setAuthToken(null);
        }
        setCsrfToken(res.csrf_token);
        if (!cancelled) setUser(res.user);
      } catch {
        if (!cancelled) setUser(null);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (user) void refreshWallet();
    else setWallet(null);
  }, [user, refreshWallet]);

  // Keep the header balance reasonably fresh while signed in.
  useInterval(() => void refreshWallet(), user ? 30_000 : null);

  const login = useCallback(async (username: string, password: string) => {
    const res = await api.login(username, password);
    setAuthToken(res.token);
    setCsrfToken(res.csrf_token);
    userRef.current = res.user;
    setUser(res.user);
    return res.user;
  }, []);

  const signup = useCallback(async (username: string, password: string, displayName?: string) => {
    const res = await api.signup(username, password, displayName);
    setAuthToken(res.token);
    setCsrfToken(res.csrf_token);
    userRef.current = res.user;
    setUser(res.user);
    return res.user;
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } finally {
      setAuthToken(null);
      setCsrfToken(null);
      userRef.current = null;
      setUser(null);
      setWallet(null);
    }
  }, []);

  const value = useMemo<AuthState>(
    () => ({
      user,
      loading,
      isAdmin: user?.role === "admin",
      wallet,
      balance: usdcBalance(wallet?.balances, wallet?.network?.name),
      login,
      signup,
      logout,
      refreshWallet,
    }),
    [user, loading, wallet, login, signup, logout, refreshWallet],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
