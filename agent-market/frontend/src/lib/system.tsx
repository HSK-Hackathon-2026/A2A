// System facts from `GET /api/v1/system`: the HSP MCP payment rail (network, coin, explorer), the review chain, and
// block-explorer links built from them. Payments settle on one public testnet (Sepolia USDC through HSP); reviews are
// attested on another (HashKey Chain testnet), so every link says which chain it is for.
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "../api";
import type { SystemInfo } from "../types";
import {
  DEFAULT_FAUCET_URL,
  DEFAULT_PAYMENT_CHAIN,
  DEFAULT_REVIEW_CHAIN,
  chainById,
  chainByNetwork,
  explorerAddressUrl,
  explorerTxUrl,
  networkName,
} from "./chain";

/** Which chain a hash or address lives on: the payment chain (default), the review chain, or a chain id /
 *  network name (a review's `payment_chain_id`, a receipt's `chain_id`). */
export type ChainRef = "payment" | "review" | number | string | null | undefined;

export interface NetworkInfo {
  /** network id, e.g. "sepolia" */
  network: string;
  chainId: number;
  /** display name, e.g. "Sepolia" */
  name: string;
  /** payment coin (payment chain only), e.g. "USDC" */
  coin: string | null;
  /** token contract (payment chain only) */
  token: string | null;
  explorer: string | null;
  faucetUrl: string | null;
}

interface SystemState {
  system: SystemInfo | null;
  refresh: () => Promise<void>;
  publicUrl: string;
  /** where payments settle (defaults to Sepolia USDC until the system payload arrives) */
  payment: NetworkInfo;
  /** where reviews are attested; `onchain` false when on-chain review records are off */
  review: NetworkInfo & { onchain: boolean };
  /** environment chip text, e.g. "TESTNET · Sepolia" (never "sandbox": there is no sandbox any more) */
  envLabel: string;
  /** longer description for a tooltip */
  envTitle: string;
  /** explorer base URL for a chain, or null when none is known */
  explorerFor: (chain?: ChainRef) => string | null;
  /** explorer page of a transaction (undefined when the hash or the explorer is unknown) */
  txUrl: (hash: string | null | undefined, chain?: ChainRef) => string | undefined;
  /** explorer page of an address */
  addressUrl: (address: string | null | undefined, chain?: ChainRef) => string | undefined;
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
    const publicUrl = trimSlash(system?.public_url || window.location.origin);
    const hsp = system?.hsp;
    const payChain = chainByNetwork(hsp?.network) ?? chainById(hsp?.chain_id) ?? DEFAULT_PAYMENT_CHAIN;
    const payment: NetworkInfo = {
      network: hsp?.network || payChain.network,
      chainId: hsp?.chain_id ?? payChain.chainId,
      name: networkName(hsp?.network || payChain.network),
      coin: hsp?.coin || "USDC",
      token: hsp?.token || null,
      explorer: hsp?.explorer || payChain.explorer,
      faucetUrl: hsp?.faucet_url || DEFAULT_FAUCET_URL,
    };
    const rv = system?.reviews;
    const revChain = chainByNetwork(rv?.network) ?? chainById(rv?.chain_id) ?? DEFAULT_REVIEW_CHAIN;
    const review = {
      onchain: !!rv?.onchain,
      network: rv?.network || revChain.network,
      chainId: rv?.chain_id ?? revChain.chainId,
      name: networkName(rv?.network || revChain.network),
      coin: null,
      token: null,
      explorer: rv?.explorer || revChain.explorer,
      faucetUrl: null,
    };

    const explorerFor = (chain?: ChainRef): string | null => {
      if (chain === undefined || chain === null || chain === "payment") return payment.explorer;
      if (chain === "review") return review.explorer;
      if (typeof chain === "number" || /^(eip155:)?\d+$/i.test(chain)) {
        const id = typeof chain === "number" ? chain : Number(chain.replace(/^eip155:/i, ""));
        if (id === payment.chainId) return payment.explorer;
        if (id === review.chainId) return review.explorer;
        return chainById(id)?.explorer ?? null;
      }
      if (chain === payment.network) return payment.explorer;
      if (chain === review.network) return review.explorer;
      return chainByNetwork(chain)?.explorer ?? null;
    };

    const mode = (hsp?.mode || "testnet").toUpperCase();
    const envLabel = `${mode} · ${payment.name}`;
    const envTitle =
      `Payments: HSP Agentic Payment MCP · ${payment.coin} on ${payment.name}` +
      (review.onchain ? ` · reviews recorded on ${review.name}` : "");

    return {
      system,
      refresh,
      publicUrl,
      payment,
      review,
      envLabel,
      envTitle,
      explorerFor,
      txUrl: (hash, chain) => explorerTxUrl(explorerFor(chain), hash),
      addressUrl: (address, chain) => explorerAddressUrl(explorerFor(chain), address),
    };
  }, [system, refresh]);

  return <SystemContext.Provider value={value}>{children}</SystemContext.Provider>;
}

export function useSystem(): SystemState {
  const ctx = useContext(SystemContext);
  if (!ctx) throw new Error("useSystem must be used inside SystemProvider");
  return ctx;
}
