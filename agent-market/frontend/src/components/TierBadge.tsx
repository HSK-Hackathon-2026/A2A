// Seller credit tier (reviews of paid calls → per-call price ceiling and payout hold).
import { formatDuration } from "../lib/format";
import type { CreditTier } from "../types";
import { Badge, cx } from "./ui";

const TIERS: Record<CreditTier, { label: string; help: string }> = {
  PLATFORM: { label: "Platform-run", help: "run by the market itself, so tier rules do not apply" },
  NEW: { label: "New", help: "not enough reviews yet" },
  BRONZE: { label: "Bronze", help: "starting to get good reviews from several buyers" },
  SILVER: { label: "Silver", help: "steadily good reviews" },
  GOLD: { label: "Gold", help: "good reviews from many buyers over a long time" },
  RESTRICTED: { label: "Restricted", help: "bad reviews from several buyers lowered the price ceiling" },
};

export function tierLabel(tier: string | null | undefined): string {
  if (!tier) return "—";
  return TIERS[tier.toUpperCase() as CreditTier]?.label ?? tier;
}

/** Payout hold of a tier as a value on its own: 0 h → paid at the next settlement. */
export function holdText(hours: number | null | undefined): string {
  if (hours === null || hours === undefined) return "—";
  return hours > 0 ? formatDuration(hours * 3600) : "None";
}

/** `seeded`: the tier rests on seeded demo history — marked with a small muted "demo" tag. */
export function TierBadge({
  tier,
  seeded,
  className,
}: {
  tier: string | null | undefined;
  seeded?: boolean;
  className?: string;
}) {
  if (!tier) return null;
  const key = tier.toUpperCase();
  const info = TIERS[key as CreditTier];
  return (
    <Badge
      dot
      className={cx("tier-badge", `tier-${key.toLowerCase()}`, className)}
      title={`Seller credit tier: ${info?.label ?? tier}${info ? ` — ${info.help}` : ""}${seeded ? " (built from seeded demo history)" : ""}`}
    >
      {info?.label ?? tier}
      {seeded && <span className="badge-sub">demo</span>}
    </Badge>
  );
}
