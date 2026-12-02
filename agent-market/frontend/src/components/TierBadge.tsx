// Seller credit tier (reviews of paid calls → per-call price ceiling and payout hold).
import type { CreditTier } from "../types";
import { Badge, cx } from "./ui";

const TIERS: Record<CreditTier, { label: string; help: string }> = {
  PLATFORM: { label: "플랫폼 운영", help: "마켓이 직접 운영하는 판매자 — 등급 규칙이 적용되지 않습니다" },
  NEW: { label: "신규", help: "리뷰가 아직 충분히 쌓이지 않은 판매자" },
  BRONZE: { label: "브론즈", help: "여러 구매자에게서 좋은 리뷰를 받기 시작한 판매자" },
  SILVER: { label: "실버", help: "꾸준히 좋은 리뷰를 받은 판매자" },
  GOLD: { label: "골드", help: "오랫동안 많은 구매자에게 좋은 리뷰를 받은 판매자" },
  RESTRICTED: { label: "제한", help: "여러 구매자에게서 나쁜 리뷰가 쌓여 가격 상한이 낮아진 판매자" },
};

export function tierLabel(tier: string | null | undefined): string {
  if (!tier) return "—";
  return TIERS[tier.toUpperCase() as CreditTier]?.label ?? tier;
}

/** Payout hold of a tier: 0 h → paid at the next settlement. */
export function holdText(hours: number | null | undefined): string {
  if (hours === null || hours === undefined) return "—";
  return hours > 0 ? `${hours}시간` : "없음";
}

/** `seeded`: the tier rests on seeded demo history — marked with a small muted "시연" tag. */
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
      title={`판매자 신용 등급: ${info?.label ?? tier}${info ? ` — ${info.help}` : ""}${seeded ? " (시연용 이력으로 만든 등급)" : ""}`}
    >
      {info?.label ?? tier}
      {seeded && <span className="badge-sub">시연</span>}
    </Badge>
  );
}
