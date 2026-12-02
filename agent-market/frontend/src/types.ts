// Types mirroring the AgentPort · Delego backend (agent_market/app.py, market.py, calls.py, chat.py, a2a*.py, delego.py)
// and its embedded spend-policy guard (agent_market/guard).

// ------------------------------------------------------------------ auth
export interface User {
  id: string;
  username: string;
  display_name: string | null;
  role: string;
  wallet_id: string | null;
  wallet_address: string | null;
  created_at: string | null;
}

export interface AuthResponse {
  user: User;
  token: string;
  /** Echo in X-CSRF-Token for human-only actions sent with the session cookie. */
  csrf_token?: string;
}

/** How the current request is authenticated: a human login session or a scoped API token. */
export interface AuthInfo {
  kind: "session" | "api_token";
  via: "cookie" | "bearer";
  scopes: string[];
  human: boolean;
  admin: boolean;
}

export interface MeResponse {
  user: User | null;
  auth?: AuthInfo | null;
  csrf_token?: string;
}

// ------------------------------------------------------------------ pricing
export type PricingModel = "per_call" | "per_unit" | "tiered";

export interface PerCallPricing {
  model: "per_call";
  price: string;
}

export interface PerUnitPricing {
  model: "per_unit";
  field: string;
  unit_size: number;
  unit_label: string;
  price_per_unit: string;
  min: string;
  max: string | null;
}

export interface PriceTier {
  price: string;
  label: string;
}

export interface TieredPricing {
  model: "tiered";
  field: string;
  default: string;
  tiers: Record<string, PriceTier>;
}

export type Pricing = PerCallPricing | PerUnitPricing | TieredPricing;

export interface PriceRow {
  label: string;
  price: string;
  fee: string;
  total: string;
  note: string;
}

export interface Quote {
  base: string;
  fee: string;
  total: string;
  fee_rate: string;
  detail: string;
  currency: string;
}

// ------------------------------------------------------------------ catalogue
export type AgentKind = "builtin" | "python" | "http";

export interface AgentStats {
  calls: number;
  successes: number;
  failures: number;
  success_rate: number | null;
  avg_ms: number | null;
  revenue_usd: string;
}

export interface ProviderRef {
  id: string;
  name: string | null;
  payout_address: string | null;
}

export interface AgentSummary {
  id: string;
  name: string;
  kind: AgentKind;
  category: string | null;
  icon: string;
  tags: string[];
  summary: string | null;
  status: string;
  provider: ProviderRef;
  pricing: Pricing;
  price_summary: string;
  fee_rate: string;
  price_list: PriceRow[];
  stats: AgentStats;
  featured: boolean;
  created_at: string | null;
  version: number | null;
  owner_user_id: string | null;
  /** The seller's credit tier (one lookup per provider in the list). */
  credit?: CreditBrief | null;
}

export interface SchemaProperty {
  type?: string;
  description?: string;
  enum?: string[];
}

export interface InputSchema {
  type?: string;
  required?: string[];
  properties?: Record<string, SchemaProperty>;
}

export interface RecentCall {
  id: string;
  status: string;
  amount: string | null;
  created_at: string | null;
  duration_ms: number | null;
  client: string | null;
}

export interface AgentDetail extends AgentSummary {
  description: string | null;
  input_schema: InputSchema;
  sample_input: Record<string, unknown>;
  endpoint: string | null;
  code: string | null;
  code_sha256: string | null;
  invoke_url: string;
  recent?: RecentCall[];
  credit?: Credit | null;
  /** 10 most recent recorded reviews */
  reviews?: Review[];
  /** recent reviews of the seller's other agents: the credit tier counts the whole seller */
  seller_reviews?: Review[];
}

export interface Category {
  category: string;
  count: number;
}

export type AgentSort = "featured" | "popular" | "new" | "price";

// ------------------------------------------------------------------ seller credit / reviews (reputation_service.py)
/** PLATFORM = run by the market itself: no price ceiling, no payout hold. */
export type CreditTier = "PLATFORM" | "NEW" | "BRONZE" | "SILVER" | "GOLD" | "RESTRICTED";

export interface CreditBrief {
  tier: CreditTier;
  exempt: boolean;
  /** highest seller price per call (before the platform fee); absent for PLATFORM */
  max_price_usd?: string | null;
  average?: string | null;
  counted?: number;
  /** non-exempt sellers: the tier rests (partly) on seeded demo history, not on purchases */
  seeded?: boolean;
}

export interface CreditExcluded {
  self_dealing: number;
  below_minimum: number;
  per_payer_cap: number;
  duplicate: number;
}

export interface Credit extends CreditBrief {
  provider_id: string;
  hold_hours?: number;
  distinct_payers?: number;
  excluded?: CreditExcluded;
}

export type ReviewStatus = "recorded" | "held" | "dropped";
/** seed = demo history put in by the platform, nothing was paid for it */
export type ReviewSource = "human" | "agent" | "seed";
export type OnchainStatus =
  /** paid from a wallet whose key the market holds: counts for the tier, never put on-chain (Delego's reviews) */
  | "market_only"
  | "none"
  | "unsigned"
  /** recorded under the earlier contract (written by the market alone), not in the one in use now */
  | "legacy"
  | "waiting"
  | "pending"
  | "recorded"
  | "skipped"
  | "failed"
  | "revoked"
  | "revoke_pending"
  | "revoke_failed"
  /** sent, never seen on-chain: waits for the operator */
  | "stuck"
  | "revoke_stuck";

export interface ReviewOnchain {
  status: OnchainStatus;
  network: string;
  uid?: string | null;
  tx_hash?: string | null;
  tx_url?: string | null;
  /** transaction that revoked the record */
  revoke_tx?: string | null;
  payment_tx?: string | null;
  payment_chain_id?: number | null;
  /** operator view only (POST /api/v1/admin/reviews/{id}/attest): the last error and how often it was tried */
  error?: string | null;
  attempts?: number | null;
  looks?: number | null;
}

/** The short review attached to a call: invocation rows, Delego history items and chat call records. */
export interface ReviewBrief {
  id: string;
  score: number;
  reason: string;
  status: ReviewStatus | "rejected" | string;
  source: ReviewSource | string;
  onchain: ReviewOnchain | null;
}

/** GET /api/v1/me/reviews — the account's own reviews, newest first. */
export interface MyReview extends Review {
  agent_name: string;
}

/** POST /api/v1/me/reviews/{id}/ticket → 200: what the paying wallet signs (EAS delegated attestation, EIP-712).
 *  409 `custody_wallet` (the market holds the payer's key: market record only), `onchain_off`, `already_out`,
 *  `wallet_busy`, `review_not_recorded`, `no_payment_tx`, `payment_not_found`; 502/422 `ticket_failed`. */
export interface ReviewTicket {
  review_id: string;
  invocation_id: string;
  score: number;
  reason: string;
  amount: string;
  payment_tx: string;
  payment_chain_id: number;
  review_chain_id: number;
  resolver: string;
  schema: string;
  recipient: string;
  /** the paying wallet: the only key whose signature is accepted */
  attester: string;
  data: string;
  nonce: number;
  /** unix seconds */
  deadline: number;
  /** EIP-712 digest to sign (0x…) */
  digest: string;
  /** the same message as EIP-712 typed data (eth_signTypedData_v4 input) */
  typed_data: Record<string, unknown>;
}

/** POST /api/v1/me/reviews/{id}/signature → 200 (422 `bad_signature`, 409 `no_ticket` / `wallet_busy`);
 *  also POST /api/v1/admin/reviews/{id}/attest. */
export interface ReviewOnchainResult {
  review_id: string;
  onchain: ReviewOnchain | null;
}

export interface Review {
  id: string;
  invocation_id: string;
  agent_id: string;
  provider_id: string;
  score: number;
  reason: string;
  status: ReviewStatus;
  source: ReviewSource;
  flags: string[];
  created_at: string;
  /** null when on-chain recording is off */
  onchain: ReviewOnchain | null;
}

/** POST /api/v1/me/reviews → 201 */
export interface ReviewSubmitted extends Review {
  credit: Credit;
}

/** 403 review_rejected / 422 review_output_rejected */
export interface ReviewViolation {
  code: string;
  name: string;
  detail: string;
  severity: string;
}

export interface AgentReviews {
  credit: Credit;
  reviews: Review[];
}

/** GET /api/v1/provider/payouts — one per provider the user owns; exempt providers carry only credit. */
export interface ProviderPayout {
  provider_id: string;
  exempt: boolean;
  releasable_usd?: string;
  held_usd?: string;
  disputed_usd?: string;
  held?: { invocation_id: string; amount: string; release_at: string }[];
  /** `refund`: how the operator's refund of this payment stands (null = no refund asked for) */
  disputed?: { invocation_id: string; amount: string; refund?: DisputeStatus | null }[];
  credit: Credit;
}

/** How a refund of a disputed payment stands. sending/unknown: the market could not learn the outcome itself. */
export type DisputeStatus = "sending" | "approval" | "unconfirmed" | "blocked" | "unknown" | "done";
export type DisputeAction = "refund" | "release" | "sent" | "not-sent";

/** GET /api/v1/admin/disputes — a payment kept back from the seller by a bad review (score ≤ 2). */
export interface Dispute {
  invocation_id: string;
  provider_id: string;
  agent_id: string;
  gross: string;
  net: string;
  /** the whole payment, fee included */
  refund_usd: string;
  paid_at: string | null;
  /** review fields are null when the review was dropped while a refund is still out */
  review_id: string | null;
  score: number | null;
  reason: string | null;
  review_status: ReviewStatus | null;
  reviewed_at: string | null;
  decision: "refund" | null;
  dispute_status: DisputeStatus | null;
  error: string | null;
  decision_id: string | null;
}

/** The market's record of the operator's decision (`status` = how its refund went). */
export interface DisputeRecord {
  invocation_id: string;
  decision: "refund" | "release";
  status: DisputeStatus;
  error?: string | null;
  decision_id?: string | null;
  tx_hash?: string | null;
}

/** POST /api/v1/admin/disputes/{id}/{action}: `release` answers with the record itself, the others with
 * `{ dispute, refund? }`. A 202 (refund out, not finished) carries only `dispute`, status approval | unconfirmed | unknown. */
export type DisputeActionResult = DisputeRecord | { dispute: DisputeRecord; refund?: unknown };

/** GET /api/v1/admin/rail — what the operator has to look at on the HSP MCP rail: paid calls that failed or were
 *  never collected and whose refund did not go out by itself, runs cut off, `mismatch` orders, and sales whose
 *  money has not reached the treasury yet (`ledger_status: "rail"` → "Mark as funded"). */
export interface RailAttention {
  flow_id: string;
  invocation_id: string;
  payer: string | null;
  amount_usd: string;
  network: string | null;
  coin: string | null;
  tx_hash: string | null;
  /** open | paid | expired | failed | mismatch */
  order_status: string;
  hsp_status: string | null;
  /** invocation status: failed | running | unredeemed | refund_failed | succeeded | … */
  call_status: string;
  error: string | null;
  refund: Refund | null;
  agent_id: string;
  created_at: string;
  /** null when the call has no ledger entry; "rail" = money still at the receiving address */
  ledger_status: string | null;
}

/** POST /api/v1/admin/rail/{invocation_id}/funded → 200 (409 `not_a_rail_earning`). */
export interface RailFundedResult {
  invocation_id: string;
  status: string;
}

// ------------------------------------------------------------------ system
export interface MarketStats {
  agents: number;
  providers: number;
  paid_calls: number;
  volume_usd: string;
  refunds: number;
  users: number;
}

/** `GET /api/v1/system` → `hsp`: the one payment rail (HSP Agentic Payment MCP, public testnet only). No secrets:
 *  the proxy and RPC URLs are reported only as booleans. */
export interface RailInfo {
  rail: "hsp-mcp" | string;
  /** always "testnet": products run only against public testnets */
  mode: "testnet" | string;
  mcp_url: string;
  /** a fixed-IP proxy is configured (HSP QA admits allow-listed IPs only) */
  proxy: boolean;
  /** last probe of the HSP MCP server; null = not asked yet */
  reachable: boolean | null;
  /** the MCP tool definitions match the reviewed ones; null = not checked (non-QA URL or not asked yet) */
  tools_pinned: boolean | null;
  /** team name HSP attributes payments to */
  merchant: string;
  /** receiving address on the payment chain */
  pay_to: string | null;
  /** payment network id, e.g. "sepolia" */
  network: string;
  chain_id: number;
  /** e.g. "USDC" */
  coin: string;
  /** token contract on the payment chain */
  token: string;
  /** HSP status that releases the seller agent, e.g. "payment-included" */
  confirmation: string;
  /** block explorer base URL of the payment chain */
  explorer: string | null;
  faucet_url?: string | null;
  payment_rpc?: boolean;
  gas_key?: boolean;
  /** the market's custodial treasury wallet (null before start-up finished) */
  treasury?: string | null;
  /** the guard holds the key of pay_to: refunds and settlements go out automatically */
  treasury_custodial?: boolean;
  /** custodial and a payment-chain node is configured */
  auto_transfers?: boolean;
  /** The spend guard runs inside the market backend (no separate service). */
  guard?: { embedded: boolean; rules: number };
}

/** `GET /api/v1/system` → `reviews`: where reviews are attested (HashKey Chain testnet). */
export interface ReviewChainInfo {
  onchain: boolean;
  network: string | null;
  chain_id: number | null;
  resolver: string | null;
  schema_uid: string | null;
  explorer: string | null;
}

/** `GET /api/v1/system` → `settlement`: automatic provider settlement. */
export interface SettlementInfo {
  auto: boolean;
  /** a treasury exists to pay from */
  possible: boolean;
  auto_transfers: boolean;
  interval_sec: number;
  min_usd: string;
  max_age_sec: number;
  last_run_at: string | null;
  last_settled: number | null;
}

export interface SystemInfo {
  hsp: RailInfo;
  reviews?: ReviewChainInfo;
  settlement?: SettlementInfo;
  /** demo sellers (with seeded review history) are listed */
  demo_sellers?: boolean;
  llm: {
    provider: string;
    base_url: string;
    model: string;
    available: boolean;
    disabled: boolean;
  };
  stats: MarketStats;
  public_url: string;
  /** Two services on one origin: AgentPort (/) and Delego (/delego). */
  services?: {
    agentport: {
      name: string;
      path: string;
      tagline: string;
      a2a: { card: string; registry: string; gateway: string };
      mcp: string;
      openai: string;
    };
    delego: { name: string; path: string; tagline: string; model: string; a2a: { card: string; endpoint: string } };
  };
}

// ------------------------------------------------------------------ A2A (AgentPort registry · Delego)
export interface A2aExtension {
  uri: string;
  required?: boolean;
  description?: string;
  params?: Record<string, unknown>;
}

export interface A2aAgentCard {
  protocolVersion: string;
  name: string;
  description: string;
  url: string;
  preferredTransport?: string;
  version?: string;
  capabilities: { streaming?: boolean; pushNotifications?: boolean; extensions?: A2aExtension[] };
  skills: { id: string; name: string; description: string; tags?: string[]; examples?: string[] }[];
  securitySchemes?: Record<string, unknown>;
  security?: Record<string, string[]>[];
}

export interface A2aRegistryEntry {
  id: string;
  name: string;
  category: string;
  icon: string;
  url: string;
  card_url: string;
  card: A2aAgentCard;
  /** the seller's credit (tier, counted reviews, average, price ceiling) */
  credit?: CreditBrief | null;
}

export interface A2aRegistry {
  registry: string;
  protocolVersion: string;
  agents: A2aRegistryEntry[];
}

/** One task Delego delegated to an AgentPort agent (from its conversations). */
export interface DelegoHistoryItem {
  id: string;
  at: string;
  session_id: string;
  session_title: string | null;
  /** the conversation was opened by an external agent over A2A */
  via_a2a: boolean;
  agent_id: string | null;
  agent: string | null;
  protocol: "a2a" | "mcp" | string;
  status: string | null;
  error: string | null;
  amount_usd: string | null;
  tx_hash: string | null;
  /** HSP order id */
  flow_id: string | null;
  /** block-explorer link of the payment transaction */
  verify_url: string | null;
  refunded: boolean;
  decision_id: string | null;
  decision: string | null;
  approval_id: string | null;
  task_id: string | null;
  arguments: string | null;
  invocation_id?: string | null;
  chain_id?: number | null;
  /** the review Delego wrote for this purchase (null: not reviewed) */
  review?: ReviewBrief | null;
  /** refund of a failed run (executed · unconfirmed · approval · manual) */
  refund?: Refund | null;
}

/** A request an external agent sent to Delego over A2A. */
export interface DelegoInbound {
  task_id: string;
  context_id: string;
  session_id: string;
  state: string;
  text: string | null;
  created_at: string;
  updated_at: string;
}

export interface DelegoHistory {
  items: DelegoHistoryItem[];
  inbound: DelegoInbound[];
  stats: { delegations: number; succeeded: number; blocked: number; paid_usd: string; agents: number; inbound: number; unconfirmed?: number };
  card_url: string;
  endpoint: string;
  registry: string;
}

// ------------------------------------------------------------------ payment flow (HSP MCP rail)
/** Five payment steps (the ids are historical; their meaning follows the HSP MCP rail):
 *  mandate = HSP order · guard = pre-signature checks + spend policy · sign = wallet signature (EIP-3009) ·
 *  hsp = HSP submit · confirmed on chain · result = redeem · agent result. */
export type StepKey = "mandate" | "guard" | "sign" | "hsp" | "result";
/** `unconfirmed`: HSP has not confirmed the payment yet (the money may have moved; never pay again). */
export type StepStatus = "done" | "running" | "blocked" | "approval" | "failed" | "unconfirmed";

export interface PolicyCheck {
  code: string;
  name: string;
  ok: boolean;
  severity: "block" | "approval" | "info" | string;
  detail: string;
}

export interface CartItem {
  label: string;
  amount: string;
  fee?: boolean;
}

export interface PaymentEvent {
  step: StepKey;
  status: StepStatus;
  title: string;
  at?: string;
  // mandate (HSP order)
  merchant?: string | null;
  amount?: string;
  token?: string | null;
  network?: string | null;
  chain_id?: number | null;
  pay_to?: string | null;
  /** HSP order id */
  flow_id?: string | null;
  /** the market's call id (= payment id): what redeem / collect take */
  invocation_id?: string | null;
  /** when the HSP order stops accepting payment */
  expires_at?: string | null;
  /** HSP's own page for the order (self-custody payers) */
  payment_url?: string | null;
  /** legacy (sandbox era) */
  cart_mandate_id?: string | null;
  /** legacy (sandbox era); `expires_at` on the HSP rail */
  cart_expiry?: string | null;
  items?: CartItem[] | null;
  label?: string | null;
  // guard (pre-signature checks + spend policy)
  detail?: string | null;
  decision_id?: string | null;
  approval_id?: string | null;
  violations?: PolicyCheck[] | null;
  /** policy rules + the pre-signature check codes (ORDER_*, QUOTE_*, TYPED_DATA_*, PAYLOAD_MATCH, …) */
  checks?: PolicyCheck[] | null;
  error?: string | null;
  // sign (EIP-3009 authorization)
  payer?: string | null;
  /** EIP-712 digest that was signed */
  mandate_hash?: string | null;
  /** when the signature stops being valid */
  valid_until?: string | null;
  signature?: string | null;
  // hsp (submit · confirmed on chain)
  hsp_status?: string | null;
  tx_hash?: string | null;
  explorer_url?: string | null;
  block_number?: number | null;
  // result (redeem)
  http_status?: number | null;
}

/** HSP's own record of a payment (`query_payment.payment` + `status`) or, for transfers, the guard's
 *  transferWithAuthorization record (`kind: "transfer"`). */
export interface GuardPayment {
  status?: string;
  status_reason?: string | null;
  // HSP payment (query_payment)
  payer_address?: string | null;
  to_pay_address?: string | null;
  pay_amount?: string | null;
  amount?: string | null;
  usd_amount?: string | null;
  /** CAIP-2, e.g. "eip155:11155111" */
  chain?: string | null;
  network?: string | null;
  token?: string | null;
  token_address?: string | null;
  tx_signature?: string | null;
  gas_fee_advanced?: boolean;
  // transfer (refund / settlement / payout)
  kind?: "transfer" | string;
  authorization?: Record<string, unknown> | null;
  chain_id?: number | null;
  sender?: string | null;
  tx_hash?: string | null;
  /** included | used_by_another_transaction | reverted | expired */
  receipt?: string | null;
  // legacy (sandbox era)
  block_number?: number | null;
  history?: PaymentHistoryEntry[] | null;
  order_amount?: string | null;
  completed_at?: string | null;
  hash?: string;
  value?: string;
  coin?: string | null;
  from_addr?: string | null;
  to_addr?: string | null;
  fail_reason?: string | null;
  confirmations?: number;
  [key: string]: unknown;
}

/** How the guard's `pay_order` ended for a payment decision. */
export type PayOutcome = "settled" | "pending" | "unknown" | "blocked" | "declined" | "failed";

export interface DecisionBrief {
  decision_id: string | null;
  result: string | null;
  summary: string | null;
  violations: PolicyCheck[] | null;
  checks: PolicyCheck[] | null;
  approval_id: string | null;
  execution_status: string | null;
  amount_usd: string | null;
  merchant_name: string | null;
  tx_hash: string | null;
  flow_id: string | null;
  signature: string | null;
  mandate_hash: string | null;
  signed_until?: string | null;
  pay_outcome?: PayOutcome | string | null;
  explorer_url?: string | null;
  payment?: GuardPayment | null;
}

/** Receipt stored on the invocation (plan §3.2). */
export interface Receipt {
  rail?: "hsp-mcp" | string;
  /** the invocation id */
  payment_id?: string;
  merchant?: string | null;
  amount: string;
  currency?: string;
  /** coin, e.g. "USDC" */
  token?: string | null;
  network?: string | null;
  chain_id?: number | null;
  pay_to?: string | null;
  payer?: string | null;
  /** HSP order id */
  flow_id?: string | null;
  status?: string | null;
  tx_hash?: string | null;
  /** block-explorer link of the payment transaction */
  explorer_url?: string | null;
  paid_at?: string | null;
  /** legacy (sandbox era) */
  cart_mandate_id?: string | null;
  payment_request_id?: string | null;
  chain?: string | null;
}

/** executed: refunded on chain · unconfirmed: sent, not seen yet · approval: waits for a person in the guard ·
 *  manual: the operator refunds by hand (the market holds no key for the receiving address, or no node). */
export type RefundStatus = "executed" | "unconfirmed" | "approval" | "manual" | "failed" | string;

export interface Refund {
  status: RefundStatus | null;
  tx_hash?: string | null;
  amount?: string;
  decision_id?: string | null;
  error?: string;
  reason?: string | null;
  note?: string | null;
  explorer_url?: string | null;
}

export type CallStatus =
  | "running"
  | "succeeded"
  | "blocked"
  | "approval_pending"
  | "approval_timeout"
  | "agent_failed"
  | "price_exceeded"
  | "payment_failed"
  /** HSP has not confirmed yet: the money may have moved. Never pay again — collect the result later. */
  | "payment_unconfirmed"
  /** refused before any order: over the seller's price ceiling for its credit tier */
  | "over_credit_cap"
  | "error"
  | "free";

export interface AgentRef {
  id: string;
  name: string;
  icon?: string | null;
}

export interface CallJob {
  id: string;
  user_id: string;
  status: CallStatus;
  events: PaymentEvent[];
  created_at: string;
  agent_id: string;
  agent?: AgentRef;
  input?: Record<string, unknown>;
  result?: unknown;
  receipt?: Receipt | null;
  decision?: DecisionBrief | null;
  error?: string | null;
  refund?: Refund | null;
  quote?: Quote | null;
  invocation_id?: string | null;
  duration_ms?: number | null;
  finished_at?: string;
  /** the market's error code when the order itself was refused (own_agent, payer_mismatch, hsp_unreachable, …) */
  code?: string | null;
  /** seller credit on `over_credit_cap` */
  credit?: Credit | CreditBrief | null;
  /** last POST …/collect */
  collected_at?: string;
}

export interface CallRequest {
  agent_id: string;
  input: Record<string, unknown>;
  max_price_usd?: string | null;
  scope_id?: string | null;
  client?: string;
  /** answer with the finished job (still collectable) */
  wait?: boolean;
}

// ------------------------------------------------------------------ HSP order paid from the buyer's own wallet
/** POST /api/v1/agents/{id}/hsp-order (and invoke without payment) → 402: the HSP order to pay (plan §3.1).
 *  The buyer pays it with its own key (`scripts/hsp-mcp-pay.py`), then redeems the result. */
export interface HspOrder {
  error: "payment_required";
  rail: "hsp-mcp" | string;
  invocation_id: string;
  /** = invocation_id */
  payment_id: string;
  /** HSP order id */
  flow_id: string;
  /** HSP's checkout page for this order */
  payment_url: string | null;
  merchant_name: string;
  pay_to: string;
  amount_usd: string;
  /** the wallet that must pay */
  payer: string;
  network: string;
  coin: string;
  chain_id: number;
  /** token contract */
  token: string;
  expires_at: string | null;
  confirmation: string;
  agent: { id: string; name: string };
  quote: Quote | null;
  /** ready-made command line for `scripts/hsp-mcp-pay.py` */
  pay_with: string | null;
}

/** Error bodies of hsp-order / redeem: 400 payer_required · 403 own_agent / over_credit_cap · 409 payer_mismatch
 *  (`bound_payer`) / input_mismatch / not_collected · 429 too_many_open_orders · 402 payment_not_confirmed
 *  (`flow_id`, `hsp_status`) · 404 unknown_order · 502 hsp_unreachable / hsp_order_refused / hsp_bad_answer /
 *  agent_failed (`refund`, `receipt`) · 503 rail_not_ready. */
export interface RailError {
  error: string;
  message?: string;
  code?: string;
  credit?: Credit | CreditBrief | null;
  bound_payer?: string | null;
  flow_id?: string | null;
  hsp_status?: string | null;
  refund?: Refund | null;
  receipt?: Receipt | null;
}

/** POST /api/v1/invocations/{id}/redeem → 200: the agent's result once HSP reports the payment. */
export interface RedeemResult {
  invocation_id: string;
  agent: AgentRef;
  result: unknown;
  quote: Quote | null;
  duration_ms: number | null;
  receipt: Receipt | null;
  status: string;
}

// ------------------------------------------------------------------ wallet / guard
/** One token balance read from the payment chain (plan §3.6). */
export interface Balance {
  network: string;
  chain_id: number;
  /** coin symbol, e.g. "USDC" */
  token: string;
  /** token contract address */
  contract: string;
  /** decimal amount */
  amount: string;
  /** atomic units */
  raw: string;
}

/** Where a wallet's money is (`wallet.network`, `GET /api/v1/me/wallet` → `network`). */
export interface WalletNetwork {
  /** network id, e.g. "sepolia" */
  name: string;
  chain_id: number;
  coin?: string;
  /** token contract */
  token?: string;
  explorer: string | null;
  faucet_url: string | null;
  /** explorer page of this wallet's address */
  address_url: string | null;
}

export interface SpendPolicy {
  enabled: boolean;
  max_per_tx_usd: string;
  daily_limit_usd: string;
  monthly_limit_usd: string | null;
  require_approval_over_usd: string | null;
  allowed_recipients: string[];
  allowed_merchants: string[];
  blocked_recipients: string[];
  allowed_networks: string[];
  allowed_tokens: string[];
  min_remaining_sec: number;
  max_cart_ttl_sec: number;
  max_signature_validity_sec: number;
  /** how much more than the agreed price HSP's quote may ask the wallet to sign (default "0.50") */
  max_quote_fee_usd?: string;
  velocity_max_tx: number;
  velocity_window_sec: number;
  block_duplicate_cart: boolean;
  require_merchant_signature: boolean;
  allowed_purposes: string[];
  /** Scope — which agents / categories Delego may buy (agent rules beat category rules) */
  skill_rules?: SkillRule[];
  default_skill_action?: PolicyAction;
  /** Method — payment channels; a missing channel is allowed */
  channel_rules?: Partial<Record<PolicyChannel, PolicyAction>>;
  time_window?: TimeWindow | null;
  /** Seller rules (payments only; each runs only when set) — who Delego may pay */
  /** sellers below this tier are not paid (RESTRICTED never is) */
  min_seller_tier?: SellerTier | null;
  /** sellers whose average is below this (0 < x ≤ 5) are not paid, once they have `min_seller_reviews` reviews */
  min_seller_score?: string | null;
  /** reviews needed before `min_seller_score` applies (default 3) */
  min_seller_reviews?: number;
  /** a smaller price ceiling for sellers nobody has reviewed yet */
  new_seller_max_usd?: string | null;
  /** > 0: the seller's on-chain review record is checked too (fewer on-chain reviews count as a new seller) */
  min_onchain_reviews?: number;
}

/** Tiers a policy can require (`SELLER_TIERS` in hspkit.policy, lowest first). */
export type SellerTier = "RESTRICTED" | "NEW" | "BRONZE" | "SILVER" | "GOLD";

export type PolicyAction = "allow" | "approval" | "block";
export type PolicyChannel = "chat" | "a2a" | "mcp" | "openai" | "web" | "api";

export interface SkillRule {
  match: "agent" | "category";
  value: string;
  action: PolicyAction;
  max_per_tx_usd: string | null;
}

export interface TimeWindow {
  start_hour: number;
  end_hour: number;
  /** 0 = Monday … 6 = Sunday */
  weekdays: number[];
  outside: "approval" | "block";
  tz_offset_hours: number;
}

export interface StudioAgent {
  id: string;
  name: string;
  category: string;
  provider: string | null;
  icon: string | null;
  samples: { label: string; amount: string }[];
}

export interface StudioCatalog {
  agents: StudioAgent[];
  categories: { name: string; agents: string[] }[];
}

export interface StudioChannel {
  id: PolicyChannel;
  label: string;
  help: string;
}

export interface PolicyStudio {
  wallet: Wallet;
  policy: SpendPolicy;
  default_policy: SpendPolicy;
  describe: string[];
  catalog: StudioCatalog;
  channels: StudioChannel[];
  llm: { available: boolean; model: string };
  examples: string[];
  rules: GuardRule[];
}

export interface PolicyChange {
  field: string;
  label: string;
  before: string;
  after: string;
}

export interface PolicyDraft {
  policy: SpendPolicy;
  changes: PolicyChange[];
  summary: string;
  explanation: string;
  notes: string[];
  source: "llm" | "rules";
  model: string | null;
  describe: string[];
  elapsed_ms: number;
}

export type SimResult = "allow" | "approval_required" | "deny";

export interface SimCell {
  result: SimResult;
  reasons: string[];
  codes: string[];
}

export interface SimRow {
  agent_id: string;
  agent_name: string;
  category: string;
  icon: string | null;
  label: string;
  amount: string;
  skill_action: PolicyAction;
  rule: SkillRule | null;
  cells: Record<string, SimCell>;
}

export interface PolicySimulation {
  channels: { id: PolicyChannel; label: string }[];
  rows: SimRow[];
  totals: Record<SimResult, number>;
  context: { spent_24h_usd: string; spent_30d_usd: string; wallet_frozen: boolean; evaluated_at: string; weekday: string };
  describe: string[];
}

export interface Wallet {
  id: string;
  project?: string;
  label: string;
  kind: string;
  owner: string | null;
  address: string;
  frozen: boolean;
  policy: SpendPolicy;
  spent_24h_usd: string;
  /** signed (not necessarily settled) in the last 24 h, from the guard's signature book */
  signed_24h_usd?: string;
  /** seconds until this wallet's live signature expires (one live signature per wallet); 0/null = none */
  signature_wait_sec?: number | null;
  created_at: string;
  /** read from the payment chain (wallet endpoints only) */
  balances?: Balance[];
  /** why the balance could not be read (no node, node did not answer) */
  balances_error?: string | null;
  network?: WalletNetwork;
  faucet_url?: string | null;
  /** the address the account pays the HSP rail from (its custodial wallet, or a bound self-custody wallet);
   *  null while the account has named none */
  paying_wallet?: string | null;
}

export interface PaymentHistoryEntry {
  status: string;
  at: string;
  reason?: string;
}

/** A verified refund credited back to the decision's budget (`context.refunds`). */
export interface GuardRefundEntry {
  amount_usd: string;
  tx_hash: string;
  decision_id: string;
  at: string;
}

export interface GuardDecisionContext {
  resource?: string;
  url?: string;
  label?: string;
  tool?: string;
  refunds?: GuardRefundEntry[];
  [key: string]: unknown;
}

export interface GuardDecision {
  id: string;
  decision_id: string;
  wallet_id: string;
  wallet_label?: string;
  payer?: string | null;
  agent?: string | null;
  scope_id?: string | null;
  purpose?: string | null;
  kind: string;
  flow_id: string | null;
  merchant_name: string | null;
  cart_mandate_id?: string | null;
  payment_request_id?: string | null;
  method_index?: number | null;
  pay_to: string | null;
  amount_usd: string;
  token?: string | null;
  network?: string | null;
  result: "allow" | "deny" | "approval_required" | string;
  /** "chat" | "mcp" | "openai" | "web" | "api" | "system" */
  channel: string;
  /** e.g. "Delego chat", "MCP (external agent)" */
  channel_label: string;
  session_id: string | null;
  session_title: string | null;
  checks?: PolicyCheck[];
  violations?: PolicyCheck[];
  summary: string;
  context?: GuardDecisionContext | null;
  items?: CartItem[] | null;
  /** EIP-712 digest that was signed */
  mandate_hash?: string | null;
  signature?: string | null;
  /** executing | executed | unconfirmed | blocked | awaiting_approval | rejected | failed | manual (transfers) */
  execution_status: string | null;
  payment?: GuardPayment | null;
  tx_hash: string | null;
  /** block-explorer link of tx_hash */
  explorer_url?: string | null;
  error: string | null;
  approval_id: string | null;
  /** the terms the buyer agreed to (merchant_name, pay_to, amount_usd, network, coin) */
  expected?: Record<string, string> | null;
  /** when the HSP order expires */
  cart_expiry?: string | null;
  /** HSP status the payment had to reach */
  wait_for?: string | null;
  pay_outcome?: PayOutcome | string | null;
  /** a signature made in this decision stays valid until … (null: none) */
  signed_until?: string | null;
  /** transfer replay of an already-used batch id */
  replayed?: boolean;
  created_at: string;
  updated_at?: string;
}

export interface WalletResponse {
  wallet: Wallet;
  balances?: Balance[];
  network?: WalletNetwork;
  faucet_url?: string | null;
  paying_wallet?: string | null;
  decisions: GuardDecision[];
}

/** PUT /api/v1/me/policy — only the fields to change. 400 `{detail}` on invalid input. */
export interface PolicyUpdate {
  enabled?: boolean;
  max_per_tx_usd?: string;
  daily_limit_usd?: string;
  /** null clears (no monthly limit) */
  monthly_limit_usd?: string | null;
  /** null clears (no human approval threshold) */
  require_approval_over_usd?: string | null;
  /** legacy */
  clear_approval?: boolean;
  allowed_merchants?: string[];
  allowed_tokens?: string[];
  max_cart_ttl_sec?: number;
  min_remaining_sec?: number;
  velocity_max_tx?: number;
  velocity_window_sec?: number;
  block_duplicate_cart?: boolean;
  require_merchant_signature?: boolean;
  skill_rules?: SkillRule[];
  default_skill_action?: PolicyAction;
  channel_rules?: Partial<Record<PolicyChannel, PolicyAction>>;
  /** null clears (no time restriction) */
  time_window?: TimeWindow | null;
  /** null clears */
  min_seller_tier?: SellerTier | null;
  /** null clears */
  min_seller_score?: string | null;
  min_seller_reviews?: number;
  /** null clears */
  new_seller_max_usd?: string | null;
  min_onchain_reviews?: number;
  max_quote_fee_usd?: string;
}

export interface Approval {
  id: string;
  decision_id: string;
  project?: string;
  wallet_id: string;
  status: string;
  note: string | null;
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
  decision: GuardDecision;
}

// ------------------------------------------------------------------ embedded spend guard (GET /api/v1/me/guard)
export interface GuardRule {
  code: string;
  name: string;
  group: string;
  severity: "block" | "approval";
  description: string;
  policy_fields: string[];
}

export interface ViolationCount {
  code: string;
  name: string;
  count: number;
}

export interface GuardChannelStat {
  channel: string;
  label: string;
  decisions: number;
  allowed: number;
  blocked: number;
  /** final result still "approval_required" (waiting, rejected, withdrawn, expired) — disjoint from allowed/blocked */
  approvals: number;
  approval_requests?: number;
  spent_usd: string;
}

export interface GuardStats {
  decisions: number;
  /** disjoint final-result buckets: allowed (auto or after approval) + approvals (not approved) + blocked = decisions */
  allowed: number;
  blocked: number;
  approvals: number;
  /** every payment that asked a human, and how many of them were approved */
  approval_requests?: number;
  approved?: number;
  pending_approvals: number;
  executed: number;
  /** paid or maybe paid, HSP has not confirmed yet (spend stays reserved) */
  unconfirmed?: number;
  failed: number;
  /** seconds until the wallet's live signature expires */
  signature_wait_sec?: number | null;
  spent_usd: string;
  blocked_usd: string;
  /** verified refunds credited back (sent by the backend, not in the original contract) */
  refunded_usd?: string;
  spent_24h_usd: string;
  spent_30d_usd: string;
  daily_limit_usd: string;
  daily_remaining_usd: string;
  monthly_limit_usd: string | null;
  monthly_remaining_usd: string | null;
  violation_codes: ViolationCount[];
  channels: GuardChannelStat[];
  last_decision_at: string | null;
}

export interface GuardBudget {
  scope_id: string;
  label: string | null;
  limit_usd: string;
  spent_usd: string;
  remaining_usd: string;
  expires_at: string | null;
  created_at: string;
  kind: "chat" | "api" | "other";
  session_id: string | null;
  session_title: string | null;
  decisions: number;
}

export interface GuardMerchant {
  name: string;
  pay_to: string[];
  source: string | null;
}

export interface GuardOverview {
  wallet: Wallet;
  stats: GuardStats;
  budgets: GuardBudget[];
  rules: GuardRule[];
  merchants: GuardMerchant[];
  default_policy: SpendPolicy;
  /** the payment rail, as in `GET /api/v1/system` → `hsp` */
  rail: RailInfo;
  /** where this wallet's money is */
  network: WalletNetwork;
  embedded: boolean;
}

export type ApprovalListStatus = "pending" | "all";

/** Query for GET /api/v1/me/decisions (newest first, caller's wallet only). */
export interface DecisionQuery {
  result?: "allow" | "deny" | "approval_required" | string | null;
  channel?: string | null;
  session_id?: string | null;
  scope_id?: string | null;
  kind?: "payment" | "transfer" | string | null;
  limit?: number;
}

// ------------------------------------------------------------------ invocations
export interface Invocation {
  id: string;
  agent_id: string;
  user_id: string | null;
  consumer: string | null;
  client: string | null;
  input: Record<string, unknown> | null;
  quote: Quote | null;
  amount: string | null;
  payment_id: string | null;
  /** HSP order id */
  flow_id: string | null;
  /** succeeded | running | failed | refunded | refund_failed | unredeemed | payment_required | expired */
  status: string;
  result: unknown;
  error: string | null;
  duration_ms: number | null;
  receipt: Receipt | null;
  refund: Refund | null;
  scope_id: string | null;
  created_at: string;
  paid_at: string | null;
  completed_at: string | null;
  agent_name: string;
  agent_icon: string | null;
  /** this call's review (any status), null when not reviewed */
  review?: ReviewBrief | null;
}

// ------------------------------------------------------------------ installs / tokens / MCP
export interface InstalledAgent extends AgentDetail {
  max_price_usd: string | null;
  installed_at: string;
}

export type TokenScope = "read" | "pay";

export interface ApiToken {
  id: string;
  prefix: string;
  label: string | null;
  scopes: TokenScope[];
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  status: "active" | "expired" | "revoked";
}

export interface ApiTokenIssued extends ApiToken {
  /** The secret — shown once. */
  token: string;
}

export interface McpServerEntry {
  command: string;
  args: string[];
  env: Record<string, string>;
}

/** GET /api/v1/mcp/config — connection snippets for MCP hosts and the OpenAI-compatible API. */
export interface McpConfig {
  mcp_url: string;
  openai_base_url: string;
  extension: { identifier: string; version: string; spec: string };
  claude_code: string;
  claude_desktop: { mcpServers: Record<string, McpServerEntry> };
  claude_code_stdio: string;
  openai_python: string;
  openai_curl_skill: string;
}

// ------------------------------------------------------------------ MandatePay (org.hsp2026/mandatepay v0.1)
export interface MpPriceRow {
  label: string;
  price?: string;
  fee?: string;
  total: string;
  note?: string;
}

/** Tool._meta["org.hsp2026/mandatepay/pricing"] and /v1/models `mandatepay.pricing`. */
export interface MpPricing {
  version?: string;
  currency?: string;
  model?: string;
  merchant?: string;
  settlement?: { rail?: string; scheme?: string; asset?: string; network?: string };
  fromUsd?: string;
  toUsd?: string;
  priceList?: MpPriceRow[];
  quoteTool?: string;
  description?: string;
}

/** HSP receipt as carried in CallToolResult._meta / OpenAI `mandatepay.receipts[]`. */
export interface MpReceipt {
  paymentId?: string | null;
  flowId?: string | null;
  merchant?: string | null;
  amountUsd?: string | null;
  currency?: string | null;
  asset?: string | null;
  network?: string | null;
  payTo?: string | null;
  payer?: string | null;
  cartMandateId?: string | null;
  paymentRequestId?: string | null;
  status?: string | null;
  txHash?: string | null;
  paidAt?: string | null;
  chainId?: number | null;
  /** block-explorer link of the payment transaction */
  verifyUrl?: string | null;
  explorerUrl?: string | null;
}

export interface MpViolation {
  code: string;
  detail?: string | null;
  name?: string | null;
  severity?: string;
  ok?: boolean;
}

/** Compact spend-policy guard decision (who said no, and why — before any signature). */
export interface MpDecision {
  decisionId?: string | null;
  result?: string | null;
  executionStatus?: string | null;
  summary?: string | null;
  amountUsd?: string | null;
  merchant?: string | null;
  signed?: boolean;
  approvalId?: string | null;
  violations?: MpViolation[] | null;
}

/** x402 v2 SettlementResponse. */
export interface MpSettlement {
  success?: boolean;
  transaction?: string | null;
  network?: string | null;
  payer?: string | null;
  errorReason?: string | null;
}

export interface MpCallSummary {
  callId: string;
  tool: string;
  agentId: string | null;
  status: string;
  amountUsd: string | null;
  txHash: string | null;
  decision: string | null;
  refund: Refund | null;
}

/** `chunk.mandatepay.summary` on the last chunk of an `agent-market/auto` stream. */
export interface MpRunSummary {
  runId: string;
  sessionId: string | null;
  mode: string;
  llm: string | null;
  receipts: MpReceipt[];
  totalUsd: string;
  calls: MpCallSummary[];
  budget: Budget | null;
}

export interface TokenUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens?: number;
}

export interface ChatCompletionChunk {
  id: string;
  object: string;
  created: number;
  model: string;
  choices: { index: number; delta: { role?: string; content?: string | null }; finish_reason: string | null }[];
  usage?: TokenUsage;
  mandatepay?: { event?: ChatEvent; summary?: MpRunSummary };
}

/** OpenAI-style request body for POST /v1/chat/completions with the MandatePay option object. */
export interface ChatCompletionRequest {
  model: string;
  stream: boolean;
  messages: { role: "user" | "assistant" | "system"; content: string }[];
  mandatepay?: {
    session_id?: string;
    budget_usd?: string;
    max_price_usd?: string;
    approval_wait_sec?: number;
    input?: Record<string, unknown>;
  };
}

export interface OpenAIModel {
  id: string;
  object: string;
  created: number;
  owned_by: string;
  mandatepay?: {
    kind: string;
    agentId?: string;
    name?: string;
    summary?: string | null;
    category?: string | null;
    pricing?: MpPricing;
    mcpTool?: string;
    llm?: string;
    llmApi?: string;
    payment?: string;
    options?: string[];
  };
}

export interface OpenAIModelList {
  object: string;
  data: OpenAIModel[];
}

export interface MandatePaySpec {
  identifier: string;
  version: string;
  markdown: string;
}

// ------------------------------------------------------------------ registration
export interface CodeTestResult {
  ok: boolean;
  result?: unknown;
  logs?: string;
  error?: string;
  issues?: string[];
  duration_ms?: number;
  sandbox?: string;
}

export interface AgentRegistration {
  kind: "python" | "http";
  name: string;
  summary?: string;
  description?: string;
  category?: string;
  tags?: string[];
  icon?: string;
  pricing: Record<string, unknown>;
  input_schema?: Record<string, unknown> | null;
  sample_input: Record<string, unknown>;
  code?: string;
  endpoint?: string;
  endpoint_secret?: string | null;
  provider_name?: string;
  payout_address?: string;
}

export interface RegisterResult {
  agent: AgentDetail;
  test: CodeTestResult;
}

// ------------------------------------------------------------------ provider / ledger
export interface LedgerProvider {
  provider_id: string;
  calls: number;
  gross: string;
  fees: string;
  net: string;
  unsettled: string;
  settled: string;
  provider_name: string | null;
  payout_address: string | null;
}

/** executed · failed · blocked · rejected (closed) · approval / unknown / unconfirmed (the operator can resolve them
 *  as sent / not sent) · manual (no node: nothing was sent) · awaiting_approval */
export type SettlementStatus =
  | "executed"
  | "failed"
  | "blocked"
  | "rejected"
  | "approval"
  | "unknown"
  | "unconfirmed"
  | "manual"
  | "awaiting_approval"
  | string;

export interface Settlement {
  id: string;
  provider_id: string;
  amount: string;
  entries: number | null;
  status: SettlementStatus;
  /** "auto" (settlement loop) or "manual" (operator) */
  mode?: string | null;
  tx_hash: string | null;
  decision_id: string | null;
  error: string | null;
  created_at: string;
  provider_name: string | null;
}

export interface Ledger {
  providers: LedgerProvider[];
  totals: { calls: number; gross: string; fees: string; unsettled: string };
  settlements: Settlement[];
  /** "all" for the operator (admin), "own" = only the providers this user owns. */
  scope?: "all" | "own";
}

export interface ProviderDashboard {
  agents: AgentDetail[];
  ledger: LedgerProvider[];
  settlements: Settlement[];
}

// ------------------------------------------------------------------ chat
export interface ChatSession {
  id: string;
  user_id: string;
  title: string | null;
  budget_usd: string;
  scope_id: string;
  created_at: string;
  updated_at: string;
}

export interface Budget {
  scope_id?: string;
  wallet_id?: string;
  label?: string | null;
  limit_usd: string;
  spent_usd: string;
  remaining_usd: string;
  expires_at?: string | null;
  created_at?: string;
}

export interface SpendItem {
  call_id?: string;
  agent: string | null;
  agent_id: string | null;
  amount: string | null;
  tx_hash: string | null;
  flow_id: string | null;
  status: string;
  refunded: boolean;
}

interface EventBase {
  at?: string;
  seq?: number;
}

/** First chunk of a `delego/auto` stream (synthesised by the OpenAI binding). */
export interface RunStartEvent extends EventBase {
  type: "run";
  run_id: string;
  session_id: string | null;
  protocol?: string;
  llm_api?: string;
}

export interface StatusEvent extends EventBase {
  type: "status";
  text: string;
}

/** A2A JSON-RPC message summary (Delego ↔ AgentPort agents; protocol inspector). */
export interface A2aMessageEvent extends EventBase {
  type: "a2a";
  call_id?: string | null;
  direction: "in" | "out";
  method: string;
  summary: string;
  payload?: unknown;
}

/** JSON-RPC level MCP message summary (conversations recorded before Delego moved to A2A). */
export interface McpMessageEvent extends EventBase {
  type: "mcp";
  call_id?: string | null;
  direction: "in" | "out";
  method: string;
  summary: string;
  payload?: unknown;
}

/** One OpenAI chat.completions round trip of the user agent's LLM. */
export interface LlmEvent extends EventBase {
  type: "llm";
  step: number;
  model: string;
  elapsed: number;
  tool_calls: { name: string; arguments: unknown }[];
  api?: string;
}

/** The LLM chose a paid skill (`call_id` set). Legacy rows carry `args` instead. */
export interface ToolCallEvent extends EventBase {
  type: "tool_call";
  call_id?: string;
  tool: string;
  agent_id?: string | null;
  title?: string | null;
  arguments?: Record<string, unknown>;
  price?: { from?: string | null; to?: string | null; list?: MpPriceRow[] | null } | null;
  /** "a2a" — delegated to an AgentPort agent over A2A */
  protocol?: string;
  agent_url?: string | null;
  /** legacy */
  args?: Record<string, unknown>;
  mode?: string;
  /** the seller's credit when the tool is a purchase or `seller_info` */
  credit?: CreditBrief | null;
  /** false for free tools (`seller_info`, `review`, `spend_guard_status`): no payment follows */
  paid?: boolean;
  /** a purchase: out of how many agents listed in the A2A registry this one was picked */
  listed?: number | null;
  /** a purchase: what picked the agent (the model's name, or "rule-based fallback") */
  picked_by?: string | null;
  /** a purchase: whether Delego read the seller's record (`seller_info`) in this request before buying */
  inspected?: boolean | null;
}

/** Delego reviewed a purchase of this run (plan §3.8). Persisted; the same object rides on the call record. */
export interface ReviewChatEvent extends EventBase {
  type: "review";
  call_id?: string | null;
  invocation_id?: string | null;
  agent_id?: string | null;
  score?: number | null;
  reason?: string | null;
  /** recorded · held (kept for the operator) · rejected (not stored; `error` says why) */
  status: "recorded" | "held" | "rejected" | string;
  review_id?: string | null;
  onchain?: ReviewOnchain | null;
  source?: "agent" | string;
  error?: string | null;
  /** what the model says it compared or recomputed before scoring (its own note; not stored with the review) */
  check?: string | null;
}

export type PaymentChatEvent = PaymentEvent & {
  type: "payment";
  call_id: string | null;
  agent_id?: string;
  tool?: string;
  wait_sec?: number;
  seq?: number;
};

export interface ApprovalRequiredEvent extends EventBase {
  type: "approval_required";
  call_id: string | null;
  approval_id: string | null;
  decision_id?: string | null;
  amount_usd?: string | null;
  summary?: string | null;
  wait_sec?: number;
}

/** Final record of one delegated (paid) task — A2A, or MCP in older conversations. Legacy rows only carry `summary`. */
/** What a `seller_info` look read about an agent's seller (the purchase card's "Inspect the seller" step). */
export interface SellerRecord {
  seller?: string | null;
  price?: string | null;
  /** reviews that count for the seller (an agent AgentPort runs: every recorded review of its seller) */
  reviews?: number | null;
  average?: string | null;
  recent_reviews?: number | null;
  onchain?: boolean | null;
}

export interface ToolResultEvent extends EventBase {
  /** a `seller_info` result: what was read */
  record?: SellerRecord | null;
  type: "tool_result";
  call_id?: string;
  tool: string;
  agent_id?: string | null;
  title?: string | null;
  status?: string;
  result?: unknown;
  text?: string;
  error?: string | null;
  receipt?: MpReceipt | null;
  settlement?: MpSettlement | null;
  decision?: MpDecision | null;
  refund?: Refund | null;
  mode?: string;
  steps?: PaymentEvent[];
  approval_id?: string | null;
  invocation_id?: string | null;
  duration_ms?: number | null;
  protocol?: string;
  agent_url?: string | null;
  a2a?: { taskId?: string | null; contextId?: string | null; state?: string | null; paymentStatus?: string | null } | null;
  /** the review Delego wrote for this purchase */
  review?: ReviewBrief | ReviewChatEvent | null;
  /** seller credit (e.g. on `over_credit_cap` or a seller-rule refusal) */
  credit?: CreditBrief | null;
  /** legacy */
  summary?: string;
  data?: unknown;
}

/** Legacy (pre-MandatePay) persisted call record. */
export interface LegacyCallEvent extends EventBase {
  type: "call";
  call_id?: string;
  status: CallStatus;
  agent: AgentRef | null;
  result?: unknown;
  receipt?: Receipt | null;
  decision?: DecisionBrief | null;
  error?: string | null;
  refund?: Refund | null;
  quote?: Quote | null;
  invocation_id?: string | null;
  duration_ms?: number | null;
  events?: PaymentEvent[] | null;
}

export interface AssistantEvent extends EventBase {
  type: "assistant";
  content: string;
  model?: string;
  usage?: TokenUsage | null;
  eval_tokens?: number;
  elapsed?: number;
}

export interface SpendEvent extends EventBase {
  type: "spend";
  items: SpendItem[];
  total: string | null;
}

export interface BudgetEvent extends EventBase {
  type: "budget";
  budget: Budget | null;
  wallet?: { balances?: Balance[] | null; spent_24h_usd?: string | null } | null;
}

export interface ErrorEvent extends EventBase {
  type: "error";
  text: string;
}

export interface DoneEvent extends EventBase {
  type: "done";
  mode?: string | null;
}

export interface KeepaliveEvent extends EventBase {
  type: "keepalive";
}

export type ChatEvent =
  | RunStartEvent
  | StatusEvent
  | A2aMessageEvent
  | McpMessageEvent
  | LlmEvent
  | ToolCallEvent
  | PaymentChatEvent
  | ApprovalRequiredEvent
  | ToolResultEvent
  | ReviewChatEvent
  | LegacyCallEvent
  | AssistantEvent
  | SpendEvent
  | BudgetEvent
  | ErrorEvent
  | DoneEvent
  | KeepaliveEvent;

export interface ChatMessage {
  id: number;
  session_id: string;
  run_id: string | null;
  role: "user" | "assistant" | "event";
  content: string | null;
  data: ChatEvent | null;
  created_at: string;
}

export interface ChatSessionDetail {
  session: ChatSession;
  messages: ChatMessage[];
  budget: Budget | null;
  running_run_id: string | null;
}

export interface ChatRun {
  id: string;
  status: "running" | "done" | string;
  events: ChatEvent[];
  next: number;
  mode: string | null;
  session_id?: string | null;
}
