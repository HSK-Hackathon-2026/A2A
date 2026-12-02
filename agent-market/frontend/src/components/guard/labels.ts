// Display labels and tones for codes and statuses returned by the embedded Spend Guard.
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

export const RESULT_LABEL: Labels = { allow: "Allowed", deny: "Blocked", approval_required: "Needs approval" };

/** execution_status of a decision (guard values + legacy market values). */
export const EXEC_STATUS: Record<string, ToneInfo> = {
  executing: { label: "Executing", tone: "info" },
  executed: { label: "Executed", tone: "success" },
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
export const PAYMENT_IN_PROGRESS = new Set(["payment-submitted", "payment-verified", "payment-processing"]);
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
  MERCHANT_SIGNATURE: "Merchant signature failed",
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
  cart: "Cart Mandate",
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
  velocity_max_tx: "Max payments per window",
  velocity_window_sec: "Rate window",
  block_duplicate_cart: "Block duplicate carts",
  require_merchant_signature: "Require merchant signature",
  skill_rules: "Agent & category rules",
  default_skill_action: "Agents without a rule",
  channel_rules: "Payment channel rules",
  time_window: "Allowed hours",
};

export const POLICY_ACTION_LABEL: Labels = { allow: "Auto-pay", approval: "Pay after human approval", block: "Block" };

export const KNOWN_TOKENS = ["USDC", "USDT", "HSK"];
