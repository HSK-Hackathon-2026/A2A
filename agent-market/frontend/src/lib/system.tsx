import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "../api";
import type { SystemInfo } from "../types";

const DEFAULT_GATEWAY = "http://localhost:4000";

interface SystemState {
  system: SystemInfo | null;
  refresh: () => Promise<void>;
  gatewayUrl: string;
  publicUrl: string;
  /** Gateway explorer page for an HSP flow (or the explorer root when unknown). */
  flowUrl: (flowId?: string | null) => string;
}

const SystemContext = createContext<SystemState | null>(null);

function trimSlash(s: string): string {
  return s.replace(/\/+$/, "");
}

export function SystemProvider({ children }: { children: ReactNode }) {
  const [system, setSystem] = useState<SystemInfo | null>(null);

  const refresh = useCallback(async () => {
    try {
      setSystem(await api.system());
    } catch {
      // keep the previous snapshot; the UI falls back to defaults
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const value = useMemo<SystemState>(() => {
    const gatewayUrl = trimSlash(system?.hsp.gateway_url || DEFAULT_GATEWAY);
    const publicUrl = trimSlash(system?.public_url || window.location.origin);
    return {
      system,
      refresh,
      gatewayUrl,
      publicUrl,
      flowUrl: (flowId) => (flowId ? `${gatewayUrl}/flow/${encodeURIComponent(flowId)}` : `${gatewayUrl}/`),
    };
  }, [system, refresh]);

  return <SystemContext.Provider value={value}>{children}</SystemContext.Provider>;
}

export function useSystem(): SystemState {
  const ctx = useContext(SystemContext);
  if (!ctx) throw new Error("useSystem must be used inside SystemProvider");
  return ctx;
}
