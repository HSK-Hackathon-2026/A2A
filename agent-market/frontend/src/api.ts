// Typed client for the AgentPort · Delego backend. Same-origin requests (Vite proxies /api in dev,
// the backend serves the built SPA in production). The HttpOnly `am_session` cookie is the
// primary credential; the login token is kept as a Bearer fallback.
import type {
  A2aAgentCard,
  A2aRegistry,
  AgentDetail,
  AgentRegistration,
  AgentReviews,
  AgentSort,
  AgentSummary,
  ApiToken,
  ApiTokenIssued,
  Approval,
  ApprovalListStatus,
  AuthResponse,
  CallJob,
  CallRequest,
  Category,
  ChatCompletionChunk,
  ChatCompletionRequest,
  ChatRun,
  ChatSession,
  ChatSessionDetail,
  CodeTestResult,
  DelegoHistory,
  DecisionQuery,
  Dispute,
  DisputeAction,
  DisputeActionResult,
  GuardDecision,
  GuardOverview,
  HspOrder,
  InstalledAgent,
  Invocation,
  Ledger,
  MandatePaySpec,
  McpConfig,
  MeResponse,
  MyReview,
  OpenAIModelList,
  PolicyDraft,
  PolicySimulation,
  PolicyStudio,
  PolicyUpdate,
  ProviderDashboard,
  ProviderPayout,
  Quote,
  RailAttention,
  RailFundedResult,
  RedeemResult,
  RegisterResult,
  Review,
  ReviewOnchainResult,
  ReviewSubmitted,
  ReviewTicket,
  Settlement,
  SpendPolicy,
  SystemInfo,
  TokenScope,
  Wallet,
  WalletResponse,
} from "./types";
import { SseParser } from "./lib/sse";

const TOKEN_KEY = "am_token";
const CSRF_COOKIE = "am_csrf";

// CSRF double submit: human-only actions sent with the session cookie must echo the session's token.
let csrfToken: string | null = null;

export function setCsrfToken(token: string | null | undefined): void {
  csrfToken = token ?? null;
}

function currentCsrf(): string | null {
  if (csrfToken) return csrfToken;
  try {
    const m = document.cookie.match(new RegExp(`(?:^|;\\s*)${CSRF_COOKIE}=([^;]+)`));
    return m ? decodeURIComponent(m[1]) : null;
  } catch {
    return null;
  }
}

function readStoredToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

let authToken: string | null = readStoredToken();
let preferBearer = false;

export function setAuthToken(token: string | null): void {
  authToken = token;
  preferBearer = false;
  try {
    if (token) window.localStorage.setItem(TOKEN_KEY, token);
    else window.localStorage.removeItem(TOKEN_KEY);
  } catch {
    // storage may be unavailable (private mode); the cookie still works
  }
}

export function getAuthToken(): string | null {
  return authToken;
}

export function enableBearerAuth(): void {
  preferBearer = true;
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, message: string, detail: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return String(err);
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

// FastAPI `detail` may be a string, an object ({message, issues|test|error}) or a 422 validation array.
export function detailMessage(detail: unknown, status: number): string {
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((d) => {
      if (isRecord(d) && "msg" in d) {
        const loc = Array.isArray(d.loc) ? d.loc.filter((x) => x !== "body").join(".") : "";
        return loc ? `${loc}: ${String(d.msg)}` : String(d.msg);
      }
      return typeof d === "string" ? d : JSON.stringify(d);
    });
    return parts.join(", ") || `HTTP ${status}`;
  }
  if (isRecord(detail)) {
    if (typeof detail.message === "string") return detail.message;
    if (typeof detail.error === "string") return detail.error;
    if (typeof detail.detail === "string") return detail.detail;
  }
  if (status === 401) return "Please sign in";
  if (status >= 500) return `Server error (HTTP ${status})`;
  return `Request failed (HTTP ${status})`;
}

type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

interface RequestOptions {
  signal?: AbortSignal;
  bearer?: boolean;
}

async function request<T>(method: Method, path: string, body?: unknown, opts: RequestOptions = {}): Promise<T> {
  const send = (withBearer: boolean) => {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (withBearer && authToken) headers.Authorization = `Bearer ${authToken}`;
    const csrf = method === "GET" ? null : currentCsrf();
    if (csrf) headers["X-CSRF-Token"] = csrf;
    return fetch(path, {
      method,
      headers,
      credentials: "include",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: opts.signal,
    });
  };

  const useBearer = opts.bearer ?? preferBearer;
  let res = await send(useBearer);
  if (res.status === 401 && authToken && !useBearer) {
    // Cookie missing or expired: retry once with the stored token.
    const retry = await send(true);
    if (retry.status !== 401) {
      preferBearer = true;
      res = retry;
    }
  }

  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!res.ok) {
    const detail = isRecord(data) && "detail" in data ? data.detail : data;
    throw new ApiError(res.status, detailMessage(detail, res.status), detail);
  }
  return data as T;
}

const get = <T>(path: string, opts?: RequestOptions) => request<T>("GET", path, undefined, opts);
const post = <T>(path: string, body: unknown = {}, opts?: RequestOptions) => request<T>("POST", path, body, opts);
const put = <T>(path: string, body: unknown) => request<T>("PUT", path, body);
const patch = <T>(path: string, body: unknown) => request<T>("PATCH", path, body);
const del = <T>(path: string) => request<T>("DELETE", path);

const enc = encodeURIComponent;

export interface AgentQuery {
  q?: string;
  category?: string | null;
  sort?: AgentSort;
}

export const api = {
  // system & auth
  system: () => get<SystemInfo>("/api/v1/system"),
  me: (opts?: RequestOptions) => get<MeResponse>("/api/v1/auth/me", opts),
  login: (username: string, password: string) => post<AuthResponse>("/api/v1/auth/login", { username, password }),
  signup: (username: string, password: string, display_name?: string) =>
    post<AuthResponse>("/api/v1/auth/signup", { username, password, display_name: display_name || null }),
  logout: () => post<{ ok: boolean }>("/api/v1/auth/logout"),

  // catalogue
  categories: () => get<Category[]>("/api/v1/categories"),
  agents: (query: AgentQuery = {}, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (query.q) params.set("q", query.q);
    if (query.category) params.set("category", query.category);
    if (query.sort) params.set("sort", query.sort);
    const qs = params.toString();
    return get<AgentSummary[]>(`/api/v1/agents${qs ? `?${qs}` : ""}`, { signal });
  },
  agent: (id: string) => get<AgentDetail>(`/api/v1/agents/${enc(id)}`),
  quote: (id: string, input: Record<string, unknown>, signal?: AbortSignal) =>
    post<Quote>(`/api/v1/agents/${enc(id)}/quote`, { input }, { signal }),

  // paid calls (the account's custodial wallet pays through the Spend Guard)
  startCall: (body: CallRequest) => post<CallJob>("/api/v1/me/calls", { client: "web", ...body }),
  getCall: (id: string) => get<CallJob>(`/api/v1/me/calls/${enc(id)}`),
  /** A call that ended `payment_unconfirmed`: ask for its result again. Never pays twice; returns the updated job. */
  collectCall: (id: string) => post<CallJob>(`/api/v1/me/calls/${enc(id)}/collect`),
  invocations: () => get<Invocation[]>("/api/v1/me/invocations"),
  /** One call record (its buyer or the operator only; 404 to anyone else). */
  invocation: (id: string) => get<Invocation>(`/api/v1/invocations/${enc(id)}`),

  // HSP order paid from the buyer's own wallet (self-custody): order → pay with the key → redeem
  /** Opens the HSP order for one call. The backend answers 402 with the order: this resolves with it. Any other
   *  answer rejects with ApiError whose `detail` is a `RailError` (payer_required, payer_mismatch, own_agent,
   *  over_credit_cap, too_many_open_orders, hsp_unreachable, …). */
  hspOrder: async (agentId: string, input: Record<string, unknown>, payer?: string | null): Promise<HspOrder> => {
    try {
      return await post<HspOrder>(`/api/v1/agents/${enc(agentId)}/hsp-order`, { input, payer: payer || null, client: "web" });
    } catch (e) {
      if (e instanceof ApiError && e.status === 402 && isRecord(e.detail) && e.detail.error === "payment_required") {
        return e.detail as unknown as HspOrder;
      }
      throw e;
    }
  },
  /** The result once HSP reports the payment. 402 `payment_not_confirmed` (not yet; ask again), 404
   *  `unknown_order`, 409 `not_collected` (refunded by the sweep), 502 `agent_failed` / `hsp_unreachable` reject
   *  with ApiError (`detail` = RailError). Never pays. */
  redeem: (invocationId: string) => post<RedeemResult>(`/api/v1/invocations/${enc(invocationId)}/redeem`),

  // wallet & embedded spend guard (only the signed-in user's wallet; policy changes and approvals are human-only)
  /** The account wallet with its balance read from the payment chain, network, faucet link and paying wallet. */
  wallet: () => get<WalletResponse>("/api/v1/me/wallet"),
  guard: (signal?: AbortSignal) => get<GuardOverview>("/api/v1/me/guard", { signal }),
  decisions: (query: DecisionQuery = {}, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (query.result) params.set("result", query.result);
    if (query.channel) params.set("channel", query.channel);
    if (query.session_id) params.set("session_id", query.session_id);
    if (query.scope_id) params.set("scope_id", query.scope_id);
    if (query.kind) params.set("kind", query.kind);
    if (query.limit) params.set("limit", String(query.limit));
    const qs = params.toString();
    return get<GuardDecision[]>(`/api/v1/me/decisions${qs ? `?${qs}` : ""}`, { signal });
  },
  decision: (id: string, signal?: AbortSignal) => get<GuardDecision>(`/api/v1/me/decisions/${enc(id)}`, { signal }),
  setPolicy: (body: PolicyUpdate) => put<Wallet>("/api/v1/me/policy", body),
  /** Spend policy page: catalogue, channels, current policy, model availability */
  policyStudio: (signal?: AbortSignal) => get<PolicyStudio>("/api/v1/me/policy/studio", { signal }),
  /** Natural language → validated policy draft (human-only; never applied by itself) */
  draftPolicy: (text: string, base?: SpendPolicy, useLlm = true) =>
    post<PolicyDraft>("/api/v1/me/policy/draft", { text, base, use_llm: useLlm }),
  /** Run the guard's policy engine on representative purchases × payment channels */
  simulatePolicy: (policy: SpendPolicy, signal?: AbortSignal) =>
    post<PolicySimulation>("/api/v1/me/policy/simulate", { policy }, { signal }),
  resetPolicy: () => post<Wallet>("/api/v1/me/guard/policy/reset"),
  /** Kill switch: while frozen every signature is blocked with WALLET_FROZEN. */
  setFrozen: (frozen: boolean) => post<Wallet>("/api/v1/me/guard/freeze", { frozen }),
  approvals: (status: ApprovalListStatus = "pending") => get<Approval[]>(`/api/v1/me/approvals?status=${status}`),
  approve: (approvalId: string, note = "") =>
    post<GuardDecision>(`/api/v1/me/approvals/${enc(approvalId)}/approve`, { note }),
  reject: (approvalId: string, note = "") =>
    post<GuardDecision>(`/api/v1/me/approvals/${enc(approvalId)}/reject`, { note }),

  // installs, tokens, MCP
  installs: () => get<InstalledAgent[]>("/api/v1/me/installs"),
  install: (agent_id: string, max_price_usd: string | null) =>
    post<{ ok: boolean }>("/api/v1/me/installs", { agent_id, max_price_usd }),
  uninstall: (agentId: string) => del<{ ok: boolean }>(`/api/v1/me/installs/${enc(agentId)}`),
  tokens: () => get<ApiToken[]>("/api/v1/me/tokens"),
  /** Human-only (login session): API tokens can never mint tokens. */
  createToken: (label: string, scopes: TokenScope[] = ["read", "pay"], ttl_days = 30) =>
    post<ApiTokenIssued>("/api/v1/me/tokens", { label, scopes, ttl_days }),
  revokeToken: (id: string) => del<ApiToken>(`/api/v1/me/tokens/${enc(id)}`),
  mcpConfig: () => get<McpConfig>("/api/v1/mcp/config"),
  openaiModels: () => get<OpenAIModelList>("/v1/models"),
  mandatepaySpec: () => get<MandatePaySpec>("/api/v1/standards/mandatepay"),

  // registration
  pythonTemplate: () => get<{ code: string }>("/api/v1/agents-template/python"),
  testCode: (code: string, input: Record<string, unknown>) =>
    post<CodeTestResult>("/api/v1/agents/test-code", { code, input }),
  registerAgent: (body: AgentRegistration) => post<RegisterResult>("/api/v1/agents", body),
  patchAgent: (id: string, body: { status?: "active" | "disabled"; summary?: string }) =>
    patch<AgentDetail>(`/api/v1/agents/${enc(id)}`, body),

  // provider & ledger
  providerDashboard: () => get<ProviderDashboard>("/api/v1/provider/dashboard"),
  ledger: () => get<Ledger>("/api/v1/ledger"),
  runSettlement: () => post<Settlement[]>("/api/v1/settlements/run"),
  /** Releasable / held / disputed earnings of the providers this user owns. */
  providerPayouts: () => get<ProviderPayout[]>("/api/v1/provider/payouts"),

  // reviews & seller credit
  agentReviews: (id: string) => get<AgentReviews>(`/api/v1/agents/${enc(id)}/reviews`),
  /** Only the payer of a succeeded paid call, once. 403/422 carry `{ error, violations }`. */
  submitReview: (invocation_id: string, score: number, reason: string) =>
    post<ReviewSubmitted>("/api/v1/me/reviews", { invocation_id, score, reason }),
  /** The account's own reviews, newest first (with the agent's name). */
  myReviews: () => get<MyReview[]>("/api/v1/me/reviews"),
  /** What the paying wallet signs to put this review on-chain (EAS typed data). 409 `custody_wallet` = the market
   *  holds that wallet's key: market record only. Other 409s: onchain_off, already_out, wallet_busy, … */
  reviewTicket: (reviewId: string) => post<ReviewTicket>(`/api/v1/me/reviews/${enc(reviewId)}/ticket`),
  /** The paying wallet's signature over the ticket (0x + 130 hex). The market then carries the review on-chain. */
  reviewSignature: (reviewId: string, signature: string) =>
    post<ReviewOnchainResult>(`/api/v1/me/reviews/${enc(reviewId)}/signature`, { signature }),
  // operator (admin) only
  heldReviews: () => get<Review[]>("/api/v1/admin/reviews/held"),
  acceptReview: (id: string) => post<Review>(`/api/v1/admin/reviews/${enc(id)}/accept`),
  dropReview: (id: string) => post<Review>(`/api/v1/admin/reviews/${enc(id)}/drop`),
  /** Where a review's on-chain record stands (with the error); `retry` starts a failed / skipped / stuck one over
   *  (a stuck one may still land: retrying can send a second transaction). 409 when on-chain records are off. */
  attestReview: (id: string, retry = false) =>
    post<ReviewOnchainResult>(`/api/v1/admin/reviews/${enc(id)}/attest${retry ? "?retry=true" : ""}`),
  /** Payments a bad review keeps back from the seller. */
  disputes: () => get<Dispute[]>("/api/v1/admin/disputes"),
  /** 4xx/5xx carry `{ error, message, dispute? }`; a refund that is out but not finished answers 202. */
  decideDispute: (invocationId: string, action: DisputeAction) =>
    post<DisputeActionResult>(`/api/v1/admin/disputes/${enc(invocationId)}/${action}`),
  /** A settlement the market could not follow (approval / unknown / unconfirmed): the operator says how it ended.
   *  409 `nothing_to_resolve`, `settlement_has_transaction`, `settlement_not_refused`. */
  resolveSettlement: (settlementId: string, outcome: "sent" | "not-sent") =>
    post<Settlement>(`/api/v1/admin/settlements/${enc(settlementId)}/${outcome}`),
  /** HSP rail: paid calls whose refund did not go out by itself, cut-off runs, mismatches, sales not yet funded. */
  adminRail: () => get<RailAttention[]>("/api/v1/admin/rail"),
  /** The operator moved a rail sale's money into the treasury: the seller's entry joins normal settlement. */
  markRailFunded: (invocationId: string) => post<RailFundedResult>(`/api/v1/admin/rail/${enc(invocationId)}/funded`),

  // chat
  chatSessions: () => get<ChatSession[]>("/api/v1/chat/sessions"),
  createChatSession: (title: string | null, budget_usd: string) =>
    post<ChatSession>("/api/v1/chat/sessions", { title: title || null, budget_usd }),
  chatSession: (id: string) => get<ChatSessionDetail>(`/api/v1/chat/sessions/${enc(id)}`),
  deleteChatSession: (id: string) => del<{ ok: boolean }>(`/api/v1/chat/sessions/${enc(id)}`),
  sendChatMessage: (id: string, text: string) =>
    post<{ run_id: string; session_id: string }>(`/api/v1/chat/sessions/${enc(id)}/messages`, { text }),
  chatRun: (runId: string, after: number, signal?: AbortSignal) =>
    get<ChatRun>(`/api/v1/chat/runs/${enc(runId)}?after=${after}`, { signal }),

  // A2A: AgentPort registry and Agent Cards, Delego history
  a2aRegistry: (signal?: AbortSignal) => get<A2aRegistry>("/a2a/agents", { signal }),
  agentCard: (id: string) => get<A2aAgentCard>(`/a2a/agents/${enc(id)}/.well-known/agent-card.json`),
  delegoCard: () => get<A2aAgentCard>("/a2a/delego/.well-known/agent-card.json"),
  delegoHistory: (limit = 100, signal?: AbortSignal) => get<DelegoHistory>(`/api/v1/delego/history?limit=${limit}`, { signal }),
};

// ------------------------------------------------------------------ OpenAI-compatible streaming (MandatePay)
export interface StreamHandlers {
  onChunk: (chunk: ChatCompletionChunk) => void;
  onKeepalive?: () => void;
}

export interface StreamOutcome {
  /** `data: [DONE]` was received (the stream ended normally). */
  done: boolean;
}

function openAiError(status: number, data: unknown): ApiError {
  if (isRecord(data) && isRecord(data.error)) {
    const msg = typeof data.error.message === "string" && data.error.message ? data.error.message : `HTTP ${status}`;
    return new ApiError(status, msg, data);
  }
  const detail = isRecord(data) && "detail" in data ? data.detail : data;
  return new ApiError(status, detailMessage(detail, status), detail);
}

/**
 * POST /v1/chat/completions with `stream: true` and parse the SSE response (`data: {chunk}` … `data: [DONE]`,
 * `: keepalive` comments). Sends the session cookie and, when a login token is stored, `Authorization: Bearer`
 * (retried once cookie-only if the stored token is stale). Rejects with ApiError for non-2xx responses.
 */
export async function streamChatCompletion(
  body: ChatCompletionRequest,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<StreamOutcome> {
  const send = (withBearer: boolean) => {
    const headers: Record<string, string> = { "Content-Type": "application/json", Accept: "text/event-stream" };
    if (withBearer && authToken) headers.Authorization = `Bearer ${authToken}`;
    const csrf = currentCsrf();
    if (csrf) headers["X-CSRF-Token"] = csrf;
    return fetch("/v1/chat/completions", {
      method: "POST",
      headers,
      credentials: "include",
      body: JSON.stringify(body),
      signal,
    });
  };
  const withBearer = !!authToken;
  let res = await send(withBearer);
  if (res.status === 401 && withBearer) res = await send(false); // nothing ran: safe to retry

  if (!res.ok) {
    const text = await res.text();
    let data: unknown = text;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      // keep the raw text
    }
    throw openAiError(res.status, data);
  }
  if (!res.body) throw new Error("Can't read the response stream (ReadableStream not supported)");

  let done = false;
  const parser = new SseParser(
    (m) => {
      if (m.data === "[DONE]") {
        done = true;
        return;
      }
      let chunk: ChatCompletionChunk | null = null;
      try {
        chunk = JSON.parse(m.data) as ChatCompletionChunk;
      } catch {
        return; // malformed line: skip
      }
      handlers.onChunk(chunk);
    },
    () => handlers.onKeepalive?.(),
  );
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  try {
    for (;;) {
      const { done: eof, value } = await reader.read();
      if (eof) break;
      parser.feed(decoder.decode(value, { stream: true }));
    }
    parser.feed(decoder.decode());
    parser.end();
  } catch (e) {
    // close the connection when a handler throws or the request is aborted
    reader.cancel().catch(() => undefined);
    throw e;
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // a pending read keeps the lock in some engines; the stream is cancelled anyway
    }
  }
  return { done };
}

