import type { ReactNode } from "react";
import { truncateMiddle } from "../lib/format";
import { copyText } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";

/** Monospace hash/address: middle-truncated, click to copy, optional explorer link. */
export function Hash({
  value,
  href,
  label = "값",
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
    if (await copyText(value)) toast.success(`${label} 복사됨`);
    else toast.error("복사하지 못했습니다");
  };
  return (
    <span className={["hash", className].filter(Boolean).join(" ")}>
      <button type="button" className="hash-btn" onClick={copy} title={`${value}\n클릭하여 복사`} aria-label={`${label} 복사: ${value}`}>
        {full ? value : truncateMiddle(value, head, tail)}
      </button>
      {href && (
        <a
          className="hash-link"
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          title="HSP Gateway 탐색기에서 보기"
          aria-label={`${label} — Gateway 탐색기에서 보기`}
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
  label = "트랜잭션",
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
      {children ?? "Gateway 탐색기에서 보기"} <span aria-hidden="true">↗</span>
    </a>
  );
}
