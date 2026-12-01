import type { ReactNode } from "react";
import { truncateMiddle } from "../lib/format";
import { copyText } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";

/** Monospace hash/address: middle-truncated, click to copy, optional explorer link. */
export function Hash({
  value,
  href,
  label = "Value",
  head = 6,
  tail = 4,
  full,
  className,
}: {
  value: string | null | undefined;
  href?: string;
  label?: string;
  head?: number;
  tail?: number;
  full?: boolean;
  className?: string;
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
        <a
          className="hash-link"
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          title="View in the HSP Gateway explorer"
          aria-label={`${label} — view in the Gateway explorer`}
        >
          ↗
        </a>
      )}
    </span>
  );
}

/** Transaction hash linked to the gateway explorer (flow page when known, explorer root otherwise). */
export function TxHash({
  hash,
  flowId,
  label = "Transaction",
}: {
  hash: string | null | undefined;
  flowId?: string | null;
  label?: string;
}) {
  const { flowUrl } = useSystem();
  return <Hash value={hash} href={hash ? flowUrl(flowId) : undefined} label={label} head={8} tail={6} />;
}

export function FlowLink({ flowId, children }: { flowId: string | null | undefined; children?: ReactNode }) {
  const { flowUrl } = useSystem();
  if (!flowId) return null;
  return (
    <a className="ext-link" href={flowUrl(flowId)} target="_blank" rel="noopener noreferrer">
      {children ?? "View in the Gateway explorer"} <span aria-hidden="true">↗</span>
    </a>
  );
}
