// Seller credit tier (reviews of paid calls → per-call price ceiling and payout hold).
import type { CreditTier } from "../types";
import { Badge, cx } from "./ui";

const TIERS: Record<CreditTier, { label: string; help: string }> = {
  PLATFORM: { label: "Platform", help: "A seller run by the market itself — tier rules do not apply" },
  NEW: { label: "New", help: "A seller without enough reviews yet" },
  BRONZE: { label: "Bronze", help: "A seller that has started to get good reviews from several buyers" },
  SILVER: { label: "Silver", help: "A seller with steadily good reviews" },
  GOLD: { label: "Gold", help: "A seller with good reviews from many buyers over a long time" },
  RESTRICTED: { label: "Restricted", help: "A seller whose price cap was lowered after bad reviews from several buyers" },
};

export function tierLabel(tier: string | null | undefined): string {
  if (!tier) return "—";
  return TIERS[tier.toUpperCase() as CreditTier]?.label ?? tier;
}

/** Payout hold of a tier: 0 h → paid at the next settlement. */
export function holdText(hours: number | null | undefined): string {
  if (hours === null || hours === undefined) return "—";
  return hours > 0 ? `${hours}h` : "None";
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
      title={`Seller credit tier: ${info?.label ?? tier}${info ? ` — ${info.help}` : ""}${seeded ? " (tier built from demo history)" : ""}`}
    >
      {info?.label ?? tier}
      {seeded && <span className="badge-sub">demo</span>}
    </Badge>
  );
}
