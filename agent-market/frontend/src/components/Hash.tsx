import { truncateMiddle } from "../lib/format";
import { copyText } from "../lib/hooks";
import { useSystem, type ChainRef } from "../lib/system";
import { useToast } from "../lib/toast";

/** Monospace hash/address: middle-truncated, click to copy, optional block-explorer link. */
export function Hash({
  value,
  href,
  label = "Value",
  head = 6,
  tail = 4,
  full,
  className,
  linkTitle = "View on the block explorer",
}: {
  value: string | null | undefined;
  href?: string;
  label?: string;
  head?: number;
  tail?: number;
  full?: boolean;
  className?: string;
  /** tooltip of the ↗ link */
  linkTitle?: string;
}) {
  const toast = useToast();
  if (!value) return <span className="muted">—</span>;
  const copy = async () => {
    if (await copyText(value)) toast.success(`${label} copied`);
    else toast.error("Couldn't copy");
  };
  return (
    <span className={["hash", className].filter(Boolean).join(" ")}>
      <button type="button" className="hash-btn" onClick={copy} title={`${value}\nClick to copy`} aria-label={`Copy ${label}: ${value}`}>
        {full ? value : truncateMiddle(value, head, tail)}
      </button>
      {href && (
        <a className="hash-link" href={href} target="_blank" rel="noopener noreferrer" title={linkTitle} aria-label={`${label} — ${linkTitle.toLowerCase()}`}>
          ↗
        </a>
      )}
    </span>
  );
}

/** Transaction hash linked to the block explorer of its chain (the payment chain unless `chain` says otherwise).
 *  `url` (e.g. a backend `explorer_url`) wins over the link built from the system payload. */
export function TxHash({
  hash,
  chain,
  url,
  label = "Transaction",
}: {
  hash: string | null | undefined;
  chain?: ChainRef;
  url?: string | null;
  label?: string;
}) {
  const { txUrl } = useSystem();
  return <Hash value={hash} href={hash ? url || txUrl(hash, chain) : undefined} label={label} head={8} tail={6} />;
}

/** Wallet / contract address linked to the block explorer of its chain. */
export function AddressHash({
  address,
  chain,
  label = "Address",
  full,
}: {
  address: string | null | undefined;
  chain?: ChainRef;
  label?: string;
  full?: boolean;
}) {
  const { addressUrl } = useSystem();
  return <Hash value={address} href={address ? addressUrl(address, chain) : undefined} label={label} full={full} />;
}

/** HSP order id (flow id): copyable text. HSP has no public page per order, so there is no link. */
export function OrderId({ flowId, label = "HSP order ID" }: { flowId: string | null | undefined; label?: string }) {
  return <Hash value={flowId} label={label} head={10} tail={4} />;
}
