// Display labels and tones for codes and statuses returned by the embedded Spend Guard.
import type { SellerTier } from "../../types";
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

/** execution_status of a decision (guard values + legacy market values). */
export const EXEC_STATUS: Record<string, ToneInfo> = {
  executing: { label: "Executing", tone: "info" },
  executed: { label: "Executed", tone: "success" },
  /** paid, or may be: HSP has not confirmed yet; spend stays reserved and it is never paid again */
  unconfirmed: { label: "Waiting for HSP", tone: "warning" },
  /** transfer with no executor (no node): nothing was sent, the operator sends it by hand */
  manual: { label: "Left to the operator", tone: "warning" },
  failed: { label: "Execution failed", tone: "danger" },
  blocked: { label: "Signing blocked", tone: "danger" },
  awaiting_approval: { label: "Awaiting approval", tone: "warning" },
  pending_approval: { label: "Awaiting approval", tone: "warning" },
  pending: { label: "Pending", tone: "warning" },
  rejected: { label: "Approval rejected", tone: "neutral" },
  expired: { label: "Approval expired", tone: "neutral" },
  not_executed: { label: "Not executed", tone: "neutral" },
};

export const APPROVAL_STATUS: Record<string, ToneInfo> = {
  pending: { label: "Awaiting approval", tone: "warning" },
  approved: { label: "Approved", tone: "success" },
  rejected: { label: "Rejected", tone: "danger" },
  expired: { label: "Expired", tone: "neutral" },
};

/** Severity of a violated rule. */
export const SEVERITY_LABEL: Labels = { block: "Blocked", approval: "Needs approval", info: "Info" };
/** Rule class (catalog). */
export const SEVERITY_RULE_LABEL: Labels = { block: "Blocking rule", approval: "Approval rule", info: "Info" };

export const CHANNEL_LABEL: Labels = {
  chat: "Delego chat",
  a2a: "A2A (external agent → Delego)",
  mcp: "MCP (external agent)",
  openai: "OpenAI-compatible API",
  web: "Web",
  api: "HTTP API",
  system: "System",
};

export const CHANNEL_ICON: Record<string, string> = {
  chat: "💬",
  a2a: "🤝",
  mcp: "🔌",
  openai: "🧠",
  web: "🖥️",
  api: "⚙️",
  system: "🛠️",
};

export const KIND_LABEL: Labels = { payment: "Payment", transfer: "Transfer" };

export const BUDGET_KIND_LABEL: Labels = { chat: "Conversation", api: "API & MCP", other: "Other" };

export const PURPOSE_LABEL: Labels = {
  refund: "Refund",
  settlement: "Settlement",
  payout: "Payout",
  "agent-call": "Agent call",
  "data-purchase": "Data purchase",
  research: "Research",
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
export const PAYMENT_STATUS_LABEL: Labels = {
  "payment-required": "Awaiting payment",
  "payment-submitted": "Submitted",
  "payment-verified": "Signature verified",
  "payment-processing": "Processing",
  "payment-included": "Included in a block",
  "payment-safe": "Confirmed (safe)",
  "payment-finalized": "Finalized",
  "payment-failed": "Failed",
};
export const PAYMENT_SHORT: Labels = {
  "payment-required": "Requested",
  "payment-submitted": "Submitted",
  "payment-verified": "Verified",
  "payment-processing": "Processing",
  "payment-included": "Included",
  "payment-safe": "Safe",
  "payment-finalized": "Finalized",
};

export const TX_STATUS: Record<string, ToneInfo> = {
  pending: { label: "Pending", tone: "warning" },
  included: { label: "Included in a block", tone: "success" },
  /** the authorization was used by another transaction first: the money moved */
  used_by_another_transaction: { label: "Included (by another transaction)", tone: "success" },
  reverted: { label: "Reverted", tone: "danger" },
  expired: { label: "Expired unused", tone: "neutral" },
  failed: { label: "Failed", tone: "danger" },
};

/** How the guard's pay_order ended (decision `pay_outcome`). */
export const PAY_OUTCOME: Record<string, ToneInfo> = {
  settled: { label: "Settled", tone: "success" },
  pending: { label: "Waiting for HSP", tone: "warning" },
  unknown: { label: "Outcome unknown", tone: "warning" },
  blocked: { label: "Blocked", tone: "danger" },
  declined: { label: "Declined", tone: "danger" },
  failed: { label: "Failed", tone: "danger" },
};

/** Fallback names for violation codes when the server sends only the code. */
export const VIOLATION_LABEL: Labels = {
  WALLET_FROZEN: "Wallet frozen",
  POLICY_DISABLED: "Policy disabled",
  AMOUNT_INVALID: "Invalid amount",
  TOTAL_MISMATCH: "Cart total mismatch",
  NETWORK_NOT_ALLOWED: "Network not allowed",
  TOKEN_NOT_ALLOWED: "Token not allowed",
  RECIPIENT_BLOCKED: "Blocked recipient",
  RECIPIENT_NOT_ALLOWED: "Recipient not allowed",
  MERCHANT_SIGNATURE: "HSP order checks failed",
  TOOLS_PINNED: "HSP MCP tools changed",
  CHAIN_CHECK: "Payment chain check failed",
  SIGNATURE_VALIDITY: "Signature valid too long",
  ORDER_STATUS: "Order not payable",
  SIGNATURE_OUTSTANDING: "Earlier signature still live",
  PAYMENT_UNRESOLVED: "Earlier payment unresolved",
  SELLER_TIER: "Seller below the minimum tier",
  SELLER_SCORE: "Seller rating too low",
  SELLER_NEW_CAP: "Over the new-seller limit",
  SELLER_ONCHAIN: "On-chain review record too thin",
  CART_EXPIRED: "Cart expired",
  CART_EXPIRING: "Cart about to expire",
  CART_TTL_TOO_LONG: "Cart validity too long",
  PER_TX_LIMIT: "Per-transaction limit exceeded",
  DAILY_LIMIT: "Daily limit exceeded",
  MONTHLY_LIMIT: "Monthly limit exceeded",
  SCOPE_BUDGET: "Conversation budget exceeded",
  SCOPE_EXPIRED: "Budget expired",
  VELOCITY: "Payment rate exceeded",
  DUPLICATE_CART: "Duplicate cart",
  PURPOSE_NOT_ALLOWED: "Purpose not allowed",
  REFERENCE_CHECK: "Reference transaction mismatch",
  APPROVAL_THRESHOLD: "Over approval threshold",
  FLOW_CONSUMED: "Cart already paid",
  // pre-signature checks (HSP order, quote, typed data, final payload)
  CONFIG_MISMATCH: "Server configuration mismatch",
  ORDER_AMOUNT: "Order amount differs",
  ORDER_MERCHANT: "Order merchant differs",
  ORDER_PAYEE: "Order recipient differs",
  ORDER_TOKEN: "Order token differs",
  PERMIT2_CONTRACT: "Unexpected Permit2 contract",
  PERMIT2_PAYEE_UNBOUND: "Recipient not bound",
  PERMIT2_SPENDER: "Unexpected Permit2 spender",
  QUOTE_EXPIRED: "Quote expired",
  QUOTE_PAYEE: "Quote recipient differs",
  QUOTE_PAYER: "Quote payer differs",
  TOKEN_MAINNET: "Mainnet token refused",
  TOKEN_UNKNOWN: "Unknown token",
  TYPED_DATA_AMOUNT_OVER: "Signed amount over the cap",
  TYPED_DATA_CHAIN: "Signed chain differs",
  TYPED_DATA_DOMAIN: "Token signing domain differs",
  TYPED_DATA_FROM: "Signed payer differs",
  TYPED_DATA_TO: "Signed recipient differs",
  TYPED_DATA_TOKEN: "Signed token differs",
  TYPED_DATA_TYPE: "Unexpected signature type",
  TYPED_DATA_VALIDITY: "Signature validity out of range",
  TYPED_DATA_VALUE: "Signed amount differs",
  PAYLOAD_MATCH: "Payload differs from the quote",
  FINAL_MATCH: "Final payload differs",
  PRESIGN_REVIEW: "A check needed a person, so nothing was signed",
  FINAL_UNVERIFIED: "Final payload not verified, so nothing was submitted",
  ATTRIBUTION: "Not attributed to the team",
  SKILL_RULE: "Agent scope rule",
  SKILL_LIMIT: "Per-agent limit exceeded",
  CHANNEL_RULE: "Payment channel rule",
  TIME_WINDOW: "Outside allowed hours",
};

/** Rule groups: the server sends English group names (shown as-is); older ids map to English too. */
export const RULE_GROUP_LABEL: Labels = {
  Control: "Control",
  Integrity: "Integrity",
  Assets: "Assets",
  Recipients: "Recipients",
  Limits: "Limits",
  Expiry: "Expiry",
  Behavior: "Behavior",
  Scope: "Scope",
  Method: "Method",
  Approval: "Approval",
  Treasury: "Treasury",
  Other: "Other",
  wallet: "Wallet status",
  status: "Wallet status",
  amount: "Amount limits",
  limits: "Amount limits",
  limit: "Amount limits",
  budget: "Conversation budget",
  scope: "Conversation budget",
  recipient: "Recipients & merchants",
  merchant: "Recipients & merchants",
  network: "Networks & tokens",
  token: "Networks & tokens",
  cart: "HSP order",
  expiry: "Expiry",
  velocity: "Frequency & duplicates",
  duplicate: "Frequency & duplicates",
  purpose: "Purpose",
  approval: "Human approval",
  integrity: "Integrity",
  treasury: "Treasury",
};

export const POLICY_FIELD_LABEL: Labels = {
  enabled: "Policy enabled",
  frozen: "Wallet frozen",
  max_per_tx_usd: "Per-transaction limit",
  daily_limit_usd: "Daily limit",
  monthly_limit_usd: "Monthly limit",
  require_approval_over_usd: "Approval threshold",
  allowed_merchants: "Allowed merchants",
  allowed_recipients: "Allowed recipient addresses",
  blocked_recipients: "Blocked recipient addresses",
  allowed_networks: "Allowed networks",
  allowed_tokens: "Allowed tokens",
  allowed_purposes: "Allowed purposes",
  min_remaining_sec: "Minimum remaining validity",
  max_cart_ttl_sec: "Maximum cart validity",
  max_signature_validity_sec: "Signature validity",
  max_quote_fee_usd: "Quote fee cap",
  velocity_max_tx: "Max payments per window",
  velocity_window_sec: "Rate window",
  block_duplicate_cart: "Block duplicate carts",
  require_merchant_signature: "Require merchant signature",
  skill_rules: "Agent & category rules",
  default_skill_action: "Agents without a rule",
  channel_rules: "Payment channel rules",
  time_window: "Allowed hours",
  min_seller_tier: "Minimum seller tier",
  min_seller_score: "Minimum seller rating",
  min_seller_reviews: "Reviews before the rating counts",
  new_seller_max_usd: "New-seller limit",
  min_onchain_reviews: "Minimum on-chain reviews",
};

/** Codes of the HSP pre-signature checks (hsp_mcp_checks), as opposed to spend-policy rules. */
export const PRESIGN_CODES = new Set([
  "CONFIG_MISMATCH",
  "ORDER_AMOUNT",
  "ORDER_MERCHANT",
  "ORDER_PAYEE",
  "ORDER_TOKEN",
  "PERMIT2_CONTRACT",
  "PERMIT2_PAYEE_UNBOUND",
  "PERMIT2_SPENDER",
  "QUOTE_EXPIRED",
  "QUOTE_PAYEE",
  "QUOTE_PAYER",
  "TOKEN_MAINNET",
  "TOKEN_UNKNOWN",
  "TYPED_DATA_AMOUNT_OVER",
  "TYPED_DATA_CHAIN",
  "TYPED_DATA_DOMAIN",
  "TYPED_DATA_FROM",
  "TYPED_DATA_TO",
  "TYPED_DATA_TOKEN",
  "TYPED_DATA_TYPE",
  "TYPED_DATA_VALIDITY",
  "TYPED_DATA_VALUE",
  "PAYLOAD_MATCH",
  "FINAL_MATCH",
  "PRESIGN_REVIEW",
  "FINAL_UNVERIFIED",
  "ATTRIBUTION",
  // order checks and the payment-chain questions asked before signing
  "MERCHANT_SIGNATURE",
  "ORDER_STATUS",
  "CHAIN_CHECK",
  "TOOLS_PINNED",
]);

/** Seller rules (policy fields min_seller_*, new_seller_max_usd, min_onchain_reviews). */
export const SELLER_RULE_CODES = new Set(["SELLER_TIER", "SELLER_SCORE", "SELLER_NEW_CAP", "SELLER_ONCHAIN"]);

/** The one-live-signature-per-wallet rule: not a policy setting; it clears by itself. */
export const SIGNATURE_HOLD_CODES = new Set(["SIGNATURE_OUTSTANDING", "PAYMENT_UNRESOLVED"]);

/** Tiers a spend policy can require, lowest first (`SELLER_TIERS` in hspkit.policy). */
export const SELLER_TIERS: SellerTier[] = ["RESTRICTED", "NEW", "BRONZE", "SILVER", "GOLD"];
export const SELLER_TIER_LABEL: Record<SellerTier, string> = {
  RESTRICTED: "Restricted",
  NEW: "New",
  BRONZE: "Bronze",
  SILVER: "Silver",
  GOLD: "Gold",
};

export const POLICY_ACTION_LABEL: Labels = { allow: "Auto-pay", approval: "Pay after human approval", block: "Block" };

/** Token suggestions for the allow list (the payment rail settles USDC). */
export const KNOWN_TOKENS = ["USDC", "USDT"];
