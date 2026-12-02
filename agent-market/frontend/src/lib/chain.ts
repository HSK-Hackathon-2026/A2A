// Public testnets the product runs on, and block-explorer links. The backend's `GET /api/v1/system` is the source
// of truth (network, chain id, explorer); the table here only fills in names and explorers until it answers, and
// for chain ids it does not mention (a review's payment transaction, an older record).
import type { Balance } from "../types";

export interface ChainFacts {
  /** network id used by the backend, e.g. "sepolia" */
  network: string;
  chainId: number;
  /** display name, e.g. "Sepolia" */
  name: string;
  explorer: string;
}

const KNOWN_CHAINS: ChainFacts[] = [
  { network: "sepolia", chainId: 11155111, name: "Sepolia", explorer: "https://sepolia.etherscan.io" },
  { network: "hashkey-testnet", chainId: 133, name: "HashKey Chain testnet", explorer: "https://testnet-explorer.hskchain.net" },
  { network: "base-sepolia", chainId: 84532, name: "Base Sepolia", explorer: "https://sepolia.basescan.org" },
];

/** Payment chain used until the system payload arrives (HSP QA settles Sepolia USDC). */
export const DEFAULT_PAYMENT_CHAIN = KNOWN_CHAINS[0];
/** Review attestations (EAS) live on HashKey Chain testnet. */
export const DEFAULT_REVIEW_CHAIN = KNOWN_CHAINS[1];
/** Circle's public testnet USDC faucet. */
export const DEFAULT_FAUCET_URL = "https://faucet.circle.com";

export function chainByNetwork(network: string | null | undefined): ChainFacts | undefined {
  if (!network) return undefined;
  const n = network.toLowerCase();
  return KNOWN_CHAINS.find((c) => c.network === n);
}

export function chainById(chainId: number | string | null | undefined): ChainFacts | undefined {
  if (chainId === null || chainId === undefined || chainId === "") return undefined;
  // CAIP-2 ("eip155:11155111") or a plain number
  const id = typeof chainId === "number" ? chainId : Number(String(chainId).replace(/^eip155:/i, ""));
  return KNOWN_CHAINS.find((c) => c.chainId === id);
}

/** "sepolia" → "Sepolia", "hashkey-testnet" → "HashKey Chain testnet"; unknown ids are shown as they are. */
export function networkName(network: string | null | undefined): string {
  if (!network) return "—";
  return chainByNetwork(network)?.name ?? network;
}

function trimSlash(s: string): string {
  return s.replace(/\/+$/, "");
}

export function explorerTxUrl(explorer: string | null | undefined, hash: string | null | undefined): string | undefined {
  if (!explorer || !hash) return undefined;
  return `${trimSlash(explorer)}/tx/${encodeURIComponent(hash)}`;
}

export function explorerAddressUrl(explorer: string | null | undefined, address: string | null | undefined): string | undefined {
  if (!explorer || !address) return undefined;
  return `${trimSlash(explorer)}/address/${encodeURIComponent(address)}`;
}

/** The balance row of `coin` on `network` (default: the first USDC row, else the first row). */
export function pickBalance(
  balances: Balance[] | null | undefined,
  network?: string | null,
  coin = "USDC",
): Balance | null {
  if (!balances || balances.length === 0) return null;
  const want = coin.toUpperCase();
  const same = (b: Balance) => (b.token ?? "").toUpperCase() === want;
  return (
    (network ? balances.find((b) => same(b) && b.network === network) : undefined) ??
    balances.find(same) ??
    balances[0] ??
    null
  );
}
