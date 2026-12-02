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

// ------------------------------------------------------------------ system
export interface MarketStats {
  agents: number;
  providers: number;
  paid_calls: number;
  volume_usd: string;
  refunds: number;
  users: number;
}

export interface SystemInfo {
  hsp: {
    mode: string;
    gateway_url: string;
    merchant: string;
    treasury: string | null;
    /** The spend guard runs inside the market backend (no separate service). */
    guard: { embedded: boolean; rules: number };
  };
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
  flow_id: string | null;
  verify_url: string | null;
  refunded: boolean;
  decision_id: string | null;
  decision: string | null;
  approval_id: string | null;
  task_id: string | null;
  arguments: string | null;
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
  stats: { delegations: number; succeeded: number; blocked: number; paid_usd: string; agents: number; inbound: number };
  card_url: string;
  endpoint: string;
  registry: string;
}

// ------------------------------------------------------------------ payment flow (x402 / HSP)
export type StepKey = "mandate" | "guard" | "sign" | "hsp" | "result";
export type StepStatus = "done" | "running" | "blocked" | "approval" | "failed";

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
  // mandate
  merchant?: string | null;
  amount?: string;
  token?: string | null;
  network?: string | null;
  pay_to?: string | null;
  flow_id?: string | null;
  cart_mandate_id?: string | null;
  cart_expiry?: string | null;
  items?: CartItem[] | null;
  label?: string | null;
  // guard
  detail?: string | null;
  decision_id?: string | null;
  approval_id?: string | null;
  violations?: PolicyCheck[] | null;
  checks?: PolicyCheck[] | null;
  // sign
  payer?: string | null;
  mandate_hash?: string | null;
  signature?: string | null;
  // hsp
  hsp_status?: string | null;
  tx_hash?: string | null;
  block_number?: number | null;
  // result
  http_status?: number | null;
}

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
}

export interface Receipt {
  payment_id?: string;
  merchant?: string | null;
  amount: string;
  currency?: string;
  token?: string | null;
  network?: string | null;
  pay_to?: string | null;
  payer?: string | null;
  cart_mandate_id?: string | null;
  payment_request_id?: string | null;
  flow_id?: string | null;
  status?: string | null;
  tx_hash?: string | null;
  chain?: string | null;
  paid_at?: string | null;
}

export interface Refund {
  status: string | null;
  tx_hash?: string | null;
  amount?: string;
  decision_id?: string | null;
  error?: string;
}

export type CallStatus =
  | "running"
  | "succeeded"
  | "blocked"
  | "approval_pending"
  | "agent_failed"
  | "price_exceeded"
  | "payment_failed"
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
}

export interface CallRequest {
  agent_id: string;
  input: Record<string, unknown>;
  max_price_usd?: string | null;
  scope_id?: string | null;
  client?: string;
}

// ------------------------------------------------------------------ wallet / guard
export interface Balance {
  token_address?: string;
  coin: string;
  network?: string;
  units?: string;
  balance: string;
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
}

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
  created_at: string;
  balances?: Balance[];
}

/** Test-USDC top-up. Simulated chain: a mint (no amount echoed). HashKey testnet: an ERC-20 transfer from the
 *  gateway relayer, capped per request; `skipped` when the relayer cannot pay (no gas / no test USDC). */
export interface FaucetResult {
  tx_hash: string | null;
  amount?: string;
  capped?: boolean;
  skipped?: boolean;
  reason?: string;
  explorer_url?: string;
}

export interface PaymentHistoryEntry {
  status: string;
  at: string;
  reason?: string;
}

/** HSP gateway payment record (payments) or simulated chain tx (transfers) attached to a decision. */
export interface GuardPayment {
  status?: string;
  status_reason?: string | null;
  tx_signature?: string | null;
  block_number?: number | null;
  history?: PaymentHistoryEntry[] | null;
  pay_amount?: string | null;
  order_amount?: string | null;
  token?: string | null;
  completed_at?: string | null;
  // chain tx (transfer decisions)
  hash?: string;
  value?: string;
  coin?: string | null;
  from_addr?: string | null;
  to_addr?: string | null;
  fail_reason?: string | null;
  confirmations?: number;
  [key: string]: unknown;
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
  mandate_hash?: string | null;
  signature?: string | null;
  execution_status: string | null;
  payment?: GuardPayment | null;
  tx_hash: string | null;
  error: string | null;
  approval_id: string | null;
  created_at: string;
  updated_at?: string;
}

export interface WalletResponse {
  wallet: Wallet;
  decisions: GuardDecision[];
  gateway_url: string;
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
  failed: number;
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
  mode: string;
  gateway_url: string;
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
  flow_id: string | null;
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
  verifyUrl?: string | null;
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

export interface Settlement {
  id: string;
  provider_id: string;
  amount: string;
  entries: number | null;
  status: string;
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
export interface ToolResultEvent extends EventBase {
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
