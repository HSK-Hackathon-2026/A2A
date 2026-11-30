import { formatUsd } from "../lib/format";

/** USD amount with up to 6 decimals (micro-payments are common here). */
export function Money({
  value,
  className,
  strong,
  title,
}: {
  value: string | number | null | undefined;
  className?: string;
  strong?: boolean;
  title?: string;
}) {
  const text = formatUsd(value);
  const cls = ["money", strong ? "money-strong" : "", className ?? ""].filter(Boolean).join(" ");
  return (
    <span className={cls} title={title}>
      {text}
    </span>
  );
}
