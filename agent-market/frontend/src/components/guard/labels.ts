// Korean labels and tones for codes and statuses returned by the embedded spend guard.
import type { Tone } from "../ui";

export type Labels = Record<string, string>;
export type ToneInfo = { label: string; tone: Tone };

export function labelOf(map: Labels, key: string | null | undefined, fallback = "—"): string {
  if (!key) return fallback;
  return map[key] ?? key;
}

export function infoOf(map: Record<string, ToneInfo>, key: string | null | undefined): ToneInfo {
  return (key && map[key]) || { label: key || "—", tone: "neutral" };
}

export const RESULT_LABEL: Labels = { allow: "허용", deny: "차단", approval_required: "승인 필요" };

/** execution_status of a decision (guard values + legacy market values). */
export const EXEC_STATUS: Record<string, ToneInfo> = {
  executing: { label: "실행 중", tone: "info" },
  executed: { label: "실행 완료", tone: "success" },
  failed: { label: "실행 실패", tone: "danger" },
  blocked: { label: "서명 차단", tone: "danger" },
  awaiting_approval: { label: "승인 대기", tone: "warning" },
  pending_approval: { label: "승인 대기", tone: "warning" },
  pending: { label: "대기", tone: "warning" },
  rejected: { label: "승인 거절", tone: "neutral" },
  expired: { label: "승인 만료", tone: "neutral" },
  not_executed: { label: "미실행", tone: "neutral" },
};

export const APPROVAL_STATUS: Record<string, ToneInfo> = {
  pending: { label: "승인 대기", tone: "warning" },
  approved: { label: "승인됨", tone: "success" },
  rejected: { label: "거절됨", tone: "danger" },
  expired: { label: "만료됨", tone: "neutral" },
};

/** Severity of a violated rule. */
export const SEVERITY_LABEL: Labels = { block: "차단", approval: "승인 필요", info: "정보" };
/** Rule class (catalog). */
export const SEVERITY_RULE_LABEL: Labels = { block: "차단 규칙", approval: "승인 규칙", info: "정보" };

export const CHANNEL_LABEL: Labels = {
  chat: "대화형 에이전트",
  mcp: "MCP (외부 에이전트)",
  openai: "OpenAI 호환 API",
  web: "웹",
  api: "HTTP API",
  system: "시스템",
};

export const CHANNEL_ICON: Record<string, string> = {
  chat: "💬",
  mcp: "🔌",
  openai: "🧠",
  web: "🖥️",
  api: "⚙️",
  system: "🛠️",
};

export const KIND_LABEL: Labels = { payment: "결제", transfer: "이체" };

export const BUDGET_KIND_LABEL: Labels = { chat: "대화 세션", api: "API·MCP", other: "기타" };

export const PURPOSE_LABEL: Labels = {
  refund: "환불",
  settlement: "정산",
  payout: "지급",
  "agent-call": "에이전트 호출",
  "data-purchase": "데이터 구매",
  research: "리서치",
};

/** HSP payment lifecycle, in order (payment-failed can follow any step). */
export const PAYMENT_FLOW = [
  "payment-required",
  "payment-submitted",
  "payment-verified",
  "payment-processing",
  "payment-included",
  "payment-safe",
  "payment-finalized",
];
export const PAYMENT_SUCCESS = new Set(["payment-included", "payment-safe", "payment-finalized"]);
export const PAYMENT_IN_PROGRESS = new Set(["payment-submitted", "payment-verified", "payment-processing"]);
export const PAYMENT_STATUS_LABEL: Labels = {
  "payment-required": "결제 대기",
  "payment-submitted": "제출됨",
  "payment-verified": "서명 검증",
  "payment-processing": "처리 중",
  "payment-included": "블록 포함",
  "payment-safe": "안전 확정",
  "payment-finalized": "최종 확정",
  "payment-failed": "실패",
};
export const PAYMENT_SHORT: Labels = {
  "payment-required": "요청",
  "payment-submitted": "제출",
  "payment-verified": "검증",
  "payment-processing": "처리",
  "payment-included": "포함",
  "payment-safe": "안전",
  "payment-finalized": "확정",
};

export const TX_STATUS: Record<string, ToneInfo> = {
  pending: { label: "블록 대기", tone: "warning" },
  included: { label: "블록 포함", tone: "success" },
  failed: { label: "실패", tone: "danger" },
};

/** Fallback names for violation codes when the server sends only the code. */
export const VIOLATION_LABEL: Labels = {
  WALLET_FROZEN: "지갑 동결",
  POLICY_DISABLED: "정책 비활성",
  AMOUNT_INVALID: "금액 오류",
  TOTAL_MISMATCH: "카트 금액 불일치",
  NETWORK_NOT_ALLOWED: "비허용 네트워크",
  TOKEN_NOT_ALLOWED: "비허용 토큰",
  RECIPIENT_BLOCKED: "차단 수신자",
  RECIPIENT_NOT_ALLOWED: "비허용 수신자",
  MERCHANT_SIGNATURE: "가맹점 서명 실패",
  CART_EXPIRED: "카트 만료",
  CART_EXPIRING: "만료 임박",
  CART_TTL_TOO_LONG: "유효기간 과다",
  PER_TX_LIMIT: "건당 한도 초과",
  DAILY_LIMIT: "일일 한도 초과",
  MONTHLY_LIMIT: "월 한도 초과",
  SCOPE_BUDGET: "세션 예산 초과",
  SCOPE_EXPIRED: "예산 만료",
  VELOCITY: "결제 빈도 초과",
  DUPLICATE_CART: "중복 카트",
  PURPOSE_NOT_ALLOWED: "비허용 용도",
  REFERENCE_CHECK: "근거 거래 불일치",
  APPROVAL_THRESHOLD: "승인 기준 초과",
  FLOW_CONSUMED: "이미 결제된 카트",
  SKILL_RULE: "스킬 범위 규칙",
  SKILL_LIMIT: "스킬별 한도 초과",
  CHANNEL_RULE: "결제 경로 규칙",
  TIME_WINDOW: "허용 시간대 밖",
};

/** Rule groups: the server may send Korean names already; known ids map to Korean. */
export const RULE_GROUP_LABEL: Labels = {
  wallet: "지갑 상태",
  status: "지갑 상태",
  amount: "금액 한도",
  limits: "금액 한도",
  limit: "금액 한도",
  budget: "세션 예산",
  scope: "세션 예산",
  recipient: "수신자·가맹점",
  merchant: "수신자·가맹점",
  network: "네트워크·토큰",
  token: "네트워크·토큰",
  cart: "Cart Mandate",
  expiry: "만료",
  velocity: "빈도·중복",
  duplicate: "빈도·중복",
  purpose: "용도",
  approval: "사람 승인",
  integrity: "무결성",
  treasury: "트레저리 (환불·정산)",
};

export const POLICY_FIELD_LABEL: Labels = {
  enabled: "정책 활성",
  frozen: "지갑 동결",
  max_per_tx_usd: "건당 한도",
  daily_limit_usd: "일일 한도",
  monthly_limit_usd: "월 한도",
  require_approval_over_usd: "사람 승인 기준",
  allowed_merchants: "허용 가맹점",
  allowed_recipients: "허용 수신 주소",
  blocked_recipients: "차단 수신 주소",
  allowed_networks: "허용 네트워크",
  allowed_tokens: "허용 토큰",
  allowed_purposes: "허용 용도",
  min_remaining_sec: "최소 잔여 유효시간",
  max_cart_ttl_sec: "최대 카트 유효기간",
  max_signature_validity_sec: "서명 유효시간",
  velocity_max_tx: "구간 내 최대 결제",
  velocity_window_sec: "빈도 측정 구간",
  block_duplicate_cart: "중복 카트 차단",
  require_merchant_signature: "가맹점 서명 필수",
  skill_rules: "스킬·카테고리 규칙",
  default_skill_action: "규칙 없는 스킬",
  channel_rules: "결제 경로 규칙",
  time_window: "허용 시간대",
};

export const POLICY_ACTION_LABEL: Labels = { allow: "자동 결제", approval: "사람 승인", block: "구매 금지" };

export const KNOWN_TOKENS = ["USDC", "USDT", "HSK"];
