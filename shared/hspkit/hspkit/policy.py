"""Spend Policy Guard — policy model and pure evaluation engine.

The guard runs *before* the wallet signs a Payment Mandate. Any violated rule with
severity ``block`` denies the signature; ``approval`` rules park the payment until a
human approves. The engine is pure (no I/O) so it is easy to test and audit; the
Spend Guard engine (agent_market.guard) gathers the context (spend history, budgets, merchant keys).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .canonical import fmt_amount, to_decimal
from .networks import TOKENS

Severity = Literal["block", "approval", "info"]
Result = Literal["allow", "deny", "approval_required"]
Action = Literal["allow", "approval", "block"]

# payment channels (who asked the wallet to pay) — the guard derives the channel from the trusted caller label
CHANNELS: dict[str, str] = {"chat": "Delego chat", "a2a": "A2A (external agent → Delego)", "mcp": "MCP (external agent)",
                            "openai": "OpenAI-compatible API", "web": "Web", "api": "HTTP API"}
ACTION_LABEL: dict[str, str] = {"allow": "Auto-pay", "approval": "Pay after human approval", "block": "Block"}
WEEKDAYS_KO = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # name kept for importers; values are English
# seller credit tiers, lowest first (the same order as hspkit.auto_pay.TIERS and hspkit.reputation)
SELLER_TIERS = ("RESTRICTED", "NEW", "BRONZE", "SILVER", "GOLD")
_NETWORKS = frozenset(t.network for t in TOKENS)


def _money_or_none(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    try:
        d = to_decimal(v)
        if d < 0:
            raise ValueError("limits must be >= 0")
        return fmt_amount(d)
    except ArithmeticError:  # decimal's own errors are not ValueErrors: an amount out of range ("1e30")
        raise ValueError("not an amount") from None


class SkillRule(BaseModel):
    """Scope rule: what the agent may buy. ``match`` an exact agent id or a catalogue category."""
    match: Literal["agent", "category"] = "category"
    value: str
    action: Action = "allow"
    max_per_tx_usd: str | None = None  # optional per-purchase cap for matching skills

    @field_validator("value")
    @classmethod
    def _value(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("skill rule value is required")
        return v

    @field_validator("max_per_tx_usd")
    @classmethod
    def _cap(cls, v: str | None) -> str | None:
        return _money_or_none(v)


class TimeWindow(BaseModel):
    """When the agent may pay (local time, default KST). Outside the window: ``outside`` (block / approval)."""
    start_hour: int = Field(9, ge=0, le=23)
    end_hour: int = Field(18, ge=1, le=24)
    weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])  # 0 = Monday
    outside: Literal["approval", "block"] = "block"
    tz_offset_hours: int = Field(9, ge=-12, le=14)

    @field_validator("weekdays")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        days = sorted({int(d) for d in v})
        if not days or any(d < 0 or d > 6 for d in days):
            raise ValueError("weekdays must be a non-empty subset of 0..6 (0 = Monday)")
        return days

    @model_validator(mode="after")
    def _span(self) -> TimeWindow:
        if self.start_hour == self.end_hour:  # 0~24 is a whole day; 9~9 is empty
            raise ValueError("time window start and end must differ")
        return self

    def contains(self, local: datetime) -> bool:
        h = local.hour
        if self.start_hour < self.end_hour:  # same-day window, e.g. 09-18
            inside, day = self.start_hour <= h < self.end_hour, local.weekday()
        else:  # overnight window, e.g. 22-06: the early hours belong to the previous day's window
            inside = h >= self.start_hour or h < self.end_hour
            day = local.weekday() if h >= self.start_hour else (local.weekday() - 1) % 7
        return inside and day in self.weekdays

    def describe(self) -> str:
        days = self.weekdays
        if days == [0, 1, 2, 3, 4]:
            d = "Weekdays"
        elif days == [5, 6]:
            d = "Weekends"
        elif len(days) == 7:
            d = "Every day"
        else:
            d = ", ".join(WEEKDAYS_KO[i] for i in days)
        return f"{d} {self.start_hour:02d}:00–{self.end_hour:02d}:00"


class SpendPolicy(BaseModel):
    enabled: bool = True
    max_per_tx_usd: str = "1.00"
    daily_limit_usd: str = "20.00"
    monthly_limit_usd: str | None = None
    require_approval_over_usd: str | None = None
    allowed_recipients: list[str] = Field(default_factory=list)
    allowed_merchants: list[str] = Field(default_factory=list)
    blocked_recipients: list[str] = Field(default_factory=list)
    # empty: the rail's payment network (the guard writes it in when it creates a wallet)
    allowed_networks: list[str] = Field(default_factory=list)
    allowed_tokens: list[str] = Field(default_factory=lambda: ["USDC", "USDT"])
    min_remaining_sec: int = 20
    max_cart_ttl_sec: int = 3 * 3600
    # HSP decides how long a quote's signature stays valid (QA: one hour); a smaller bound here refuses such quotes
    max_signature_validity_sec: int = Field(3600, ge=1)
    # HSP's quote for signing is the price plus its conversion and network fee. How much more than the agreed price
    # one payment may be signed for; above it the payment is refused before any signature
    max_quote_fee_usd: str = "0.50"
    velocity_max_tx: int = 30
    velocity_window_sec: int = 60
    block_duplicate_cart: bool = True
    require_merchant_signature: bool = True
    allowed_purposes: list[str] = Field(default_factory=list)
    # scope: which skills / categories the agent may buy, and how
    skill_rules: list[SkillRule] = Field(default_factory=list)
    default_skill_action: Action = "allow"
    # method: which payment channels may spend, and when
    channel_rules: dict[str, Action] = Field(default_factory=dict)
    time_window: TimeWindow | None = None
    # seller rules (payments only; each runs only when set): the seller's credit at the market and on chain
    min_seller_tier: str | None = None        # sellers below this tier are not paid (RESTRICTED never is)
    min_seller_score: str | None = None       # …nor sellers whose average is below this, once they have enough reviews
    min_seller_reviews: int = Field(3, ge=0)  # reviews needed before min_seller_score applies
    new_seller_max_usd: str | None = None     # a smaller ceiling for sellers nobody has reviewed yet
    min_onchain_reviews: int = Field(0, ge=0)  # > 0: the seller's on-chain review record is checked as well

    @field_validator("max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd",
                     "new_seller_max_usd")
    @classmethod
    def _money(cls, v: str | None) -> str | None:
        return _money_or_none(v)

    @field_validator("max_quote_fee_usd")
    @classmethod
    def _fee(cls, v: str) -> str:
        out = _money_or_none(v)
        if out is None:
            raise ValueError("max_quote_fee_usd must be an amount of 0 or more")
        return out

    @field_validator("min_seller_score")
    @classmethod
    def _score(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        d = to_decimal(v)
        if d <= 0 or d > 5:
            raise ValueError("min_seller_score must be between 0 and 5 (reviews score 1–5)")
        return fmt_amount(d)

    @field_validator("min_seller_tier")
    @classmethod
    def _tier(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        t = v.strip().upper()
        if t not in SELLER_TIERS:
            raise ValueError(f"min_seller_tier must be one of {', '.join(SELLER_TIERS)}")
        return t

    @field_validator("allowed_networks")
    @classmethod
    def _networks(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for n in v:
            n = (n or "").strip()
            if not n:
                continue
            if n not in _NETWORKS:
                raise ValueError(f"unknown network: {n}")
            if n not in out:
                out.append(n)
        return out

    @field_validator("channel_rules")
    @classmethod
    def _channels(cls, v: dict[str, Action]) -> dict[str, Action]:
        unknown = set(v) - set(CHANNELS)
        if unknown:
            raise ValueError(f"unknown channel(s): {', '.join(sorted(unknown))} (allowed: {', '.join(CHANNELS)})")
        return {k: a for k, a in v.items() if a != "allow"}  # "allow" is the default — keep the map minimal

    @field_validator("skill_rules")
    @classmethod
    def _rules(cls, v: list[SkillRule]) -> list[SkillRule]:
        out: dict[tuple[str, str], SkillRule] = {}
        for r in v:  # one rule per target; a later rule for the same target wins
            out[(r.match, r.value.lower())] = r
        return list(out.values())

    @field_validator("allowed_recipients", "blocked_recipients")
    @classmethod
    def _addrs(cls, v: list[str]) -> list[str]:
        return [a.strip().lower() for a in v if a and a.strip()]


class PaymentIntent(BaseModel):
    kind: Literal["payment", "transfer"] = "payment"
    payer: str
    merchant_name: str | None = None
    pay_to: str
    amount_usd: str
    token: str
    network: str
    cart_mandate_id: str | None = None
    payment_request_id: str | None = None
    cart_expiry: datetime | None = None
    authorized_at: datetime | None = None  # JWT iat (cart issue time)
    merchant_signature: Literal["valid", "invalid", "hash_mismatch", "expired", "unknown_merchant", "not_applicable"] = "not_applicable"
    totals_consistent: bool = True
    purpose: str | None = None
    scope_id: str | None = None
    reference_ok: bool | None = None  # transfers: refund/settlement reference verified
    reference_detail: str | None = None
    # what is being bought and through which channel (resolved by the guard from trusted server-side data)
    agent_id: str | None = None
    agent_name: str | None = None
    category: str | None = None
    channel: str | None = None
    # the seller's credit (resolved by the host from its own records; None = not known)
    seller_exempt: bool | None = None          # a seller the market itself runs: no seller rule applies
    seller_tier: str | None = None
    seller_score: str | None = None            # average review score at the market
    seller_reviews: int | None = None          # reviews counted at the market
    seller_onchain_reviews: int | None = None  # reviews the review contract holds (read from the chain)
    seller_onchain_average: str | None = None
    seller_onchain_claimed: int | None = None  # how many on-chain reviews the market says the seller has
    listed_price_usd: str | None = None        # the seller's listed price (before market fees)


class ScopeState(BaseModel):
    scope_id: str
    label: str | None = None
    limit_usd: str
    spent_usd: str = "0"
    expires_at: datetime | None = None


class GuardContext(BaseModel):
    now: datetime
    wallet_frozen: bool = False
    spent_24h_usd: str = "0"
    spent_30d_usd: str = "0"
    tx_in_window: int = 0
    duplicate_cart: bool = False
    scope: ScopeState | None = None
    scope_missing: bool = False
    merchant_addresses: dict[str, list[str]] = Field(default_factory=dict)  # trusted directory name -> pay_to list
    default_network: str | None = None  # the rail's network: what an empty ``allowed_networks`` allows


class Check(BaseModel):
    code: str
    name: str
    ok: bool
    severity: Severity = "block"
    detail: str = ""


class Decision(BaseModel):
    result: Result
    checks: list[Check]
    violations: list[Check]
    summary: str


def _usd(v: Decimal | str) -> str:
    return "$" + fmt_amount(v)


def match_skill_rule(policy: SpendPolicy, agent_id: str | None, category: str | None) -> SkillRule | None:
    """Most specific rule for a purchase: an agent rule beats a category rule."""
    aid, cat = (agent_id or "").lower(), (category or "").lower()
    for r in policy.skill_rules:
        if r.match == "agent" and aid and r.value.lower() == aid:
            return r
    for r in policy.skill_rules:
        if r.match == "category" and cat and r.value.lower() == cat:
            return r
    return None


def skill_action(policy: SpendPolicy, agent_id: str | None, category: str | None) -> tuple[Action, SkillRule | None]:
    r = match_skill_rule(policy, agent_id, category)
    return (r.action if r else policy.default_skill_action), r


def _int_or_none(v: int | None) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def seller_checks(policy: SpendPolicy, intent: PaymentIntent) -> list[Check]:
    """The seller rules (ported from ``hspkit.auto_pay.seller_ok`` / ``seller_chain_reason``). A seller the market
    runs itself passes. A fact a rule needs that is not known fails that rule: a seller nobody can vouch for is not
    paid on the strength of what is missing."""
    out: list[Check] = []
    exempt = intent.seller_exempt is True
    price = to_decimal(intent.amount_usd)
    if intent.listed_price_usd:  # the cap is on what moves, and never below the seller's own price
        price = max(price, to_decimal(intent.listed_price_usd))
    reviews = _int_or_none(intent.seller_reviews)
    who = intent.agent_name or intent.agent_id or "the seller"

    def add(code: str, name: str, ok: bool, detail: str) -> None:
        out.append(Check(code=code, name=name, ok=ok, severity="block", detail=detail))

    if policy.min_seller_tier is not None:
        tier = (intent.seller_tier or "").upper() or None
        if exempt:
            add("SELLER_TIER", "Seller tier", True, f"{who} is run by the market itself")
        elif tier not in SELLER_TIERS:
            add("SELLER_TIER", "Seller tier", False, f"The tier of {who} is not known ({intent.seller_tier!r})")
        else:
            ok = tier != "RESTRICTED" and SELLER_TIERS.index(tier) >= SELLER_TIERS.index(policy.min_seller_tier)
            add("SELLER_TIER", "Seller tier", ok, f"{who} is {tier} (policy: {policy.min_seller_tier} or higher)")
    if policy.min_seller_score is not None:
        need = to_decimal(policy.min_seller_score)
        if exempt:
            add("SELLER_SCORE", "Seller rating", True, f"{who} is run by the market itself")
        elif reviews is None:
            add("SELLER_SCORE", "Seller rating", False, f"The review count of {who} is not known")
        elif reviews < policy.min_seller_reviews:
            add("SELLER_SCORE", "Seller rating", True,
                f"{reviews} review(s): the minimum average applies from {policy.min_seller_reviews} reviews")
        elif intent.seller_score is None:
            add("SELLER_SCORE", "Seller rating", False, f"The average review score of {who} is not known")
        else:
            avg = to_decimal(intent.seller_score)
            add("SELLER_SCORE", "Seller rating", avg >= need,
                f"Average {fmt_amount(avg)} over {reviews} review(s) (policy minimum {fmt_amount(need)})")
    if policy.new_seller_max_usd is not None:
        cap = to_decimal(policy.new_seller_max_usd)
        if exempt:
            add("SELLER_NEW_CAP", "New seller limit", True, f"{who} is run by the market itself")
        elif price <= cap:
            add("SELLER_NEW_CAP", "New seller limit", True, f"{_usd(price)} is within the new-seller limit {_usd(cap)}")
        elif reviews is None:
            add("SELLER_NEW_CAP", "New seller limit", False,
                f"{_usd(price)} is over the new-seller limit {_usd(cap)} and the review count of {who} is not known")
        else:
            add("SELLER_NEW_CAP", "New seller limit", reviews > 0,
                f"{who} has {reviews} review(s); unreviewed sellers are paid at most {_usd(cap)} (price {_usd(price)})")
    if policy.min_onchain_reviews > 0:
        name = "On-chain review record"
        count = _int_or_none(intent.seller_onchain_reviews)
        claimed = _int_or_none(intent.seller_onchain_claimed) or 0
        if exempt:
            add("SELLER_ONCHAIN", name, True, f"{who} is run by the market itself")
        elif count is None:
            add("SELLER_ONCHAIN", name, False,
                f"The on-chain review record of {who} could not be read (no node, or not the buyer-signed contract)")
        elif count < claimed:
            add("SELLER_ONCHAIN", name, False,
                f"The market reports {claimed} on-chain review(s), the chain holds {count}")
        elif (policy.min_seller_score is not None and count >= policy.min_seller_reviews
              and intent.seller_onchain_average is None):
            add("SELLER_ONCHAIN", name, False,
                f"{who} has {count} on-chain review(s), but their on-chain average is not known")
        elif (policy.min_seller_score is not None and count >= policy.min_seller_reviews
              and to_decimal(intent.seller_onchain_average) < to_decimal(policy.min_seller_score)):
            add("SELLER_ONCHAIN", name, False,
                f"On-chain average {fmt_amount(to_decimal(intent.seller_onchain_average))} over {count} review(s) is "
                f"below the policy minimum {policy.min_seller_score}")
        elif (count < policy.min_onchain_reviews and policy.new_seller_max_usd is not None
              and price > to_decimal(policy.new_seller_max_usd)):
            add("SELLER_ONCHAIN", name, False,
                f"{count} on-chain review(s) (fewer than {policy.min_onchain_reviews}): paid at most "
                f"{_usd(policy.new_seller_max_usd)} (price {_usd(price)})")
        else:
            add("SELLER_ONCHAIN", name, True, f"{count} on-chain review(s)")
    return out


def evaluate(policy: SpendPolicy, intent: PaymentIntent, ctx: GuardContext) -> Decision:
    checks: list[Check] = []

    def add(code: str, name: str, ok: bool, detail: str, severity: Severity = "block") -> None:
        checks.append(Check(code=code, name=name, ok=ok, severity=severity, detail=detail))

    amount = to_decimal(intent.amount_usd)
    pay_to = intent.pay_to.lower()

    # 0. kill switches
    add("WALLET_FROZEN", "Freeze wallet", not ctx.wallet_frozen,
        "The wallet is frozen; every signature is blocked" if ctx.wallet_frozen else "Wallet active")
    add("POLICY_DISABLED", "Policy enabled", policy.enabled,
        "The policy is turned off, so no payment is allowed" if not policy.enabled else "Policy enabled")

    # 1. amount sanity
    add("AMOUNT_INVALID", "Valid amount", amount > 0, f"Payment amount {_usd(amount)}")
    if intent.kind == "payment":
        add("TOTAL_MISMATCH", "Cart total consistency", intent.totals_consistent,
            "Display items add up to the payment amount" if intent.totals_consistent
            else "Display items do not add up to the amount to sign")

    # 2. network / token
    networks = policy.allowed_networks or ([ctx.default_network] if ctx.default_network else [])
    add("NETWORK_NOT_ALLOWED", "Allowed networks", intent.network in networks,
        f"{intent.network} ({'allowed' if intent.network in networks else 'not in the allow list'})")
    tok_ok = intent.token.upper() in {t.upper() for t in policy.allowed_tokens}
    add("TOKEN_NOT_ALLOWED", "Allowed tokens", tok_ok, f"{intent.token} ({'allowed' if tok_ok else 'not in the allow list'})")

    # 3. recipient
    blocked = pay_to in policy.blocked_recipients
    add("RECIPIENT_BLOCKED", "Blocked recipients", not blocked,
        f"Recipient address {intent.pay_to} is on the block list" if blocked else "Not on the block list")
    allowed_by_addr = pay_to in policy.allowed_recipients
    allowed_by_merchant = False
    merchant_note = ""
    if intent.merchant_name and intent.merchant_name in policy.allowed_merchants:
        registered = [a.lower() for a in ctx.merchant_addresses.get(intent.merchant_name, [])]
        if pay_to in registered:
            allowed_by_merchant = True
        else:
            merchant_note = (f" — '{intent.merchant_name}' is an allowed merchant, but this is not one of its registered "
                             "receiving addresses")
    rec_ok = allowed_by_addr or allowed_by_merchant
    add("RECIPIENT_NOT_ALLOWED", "Allowed recipients", rec_ok,
        (f"Recipient {intent.merchant_name or ''} {intent.pay_to} allowed" if rec_ok
         else f"Recipient {intent.merchant_name or '?'} {intent.pay_to} is not an allowed recipient{merchant_note}"))

    # 4. the merchant's order (the guard sets merchant_signature from the HSP order checks)
    if intent.kind == "payment":
        ms, name = intent.merchant_signature, "HSP order checks"
        if ms == "valid":
            add("MERCHANT_SIGNATURE", name, True,
                "The HSP order matches the agreed terms and the merchant's registered receiving address")
        elif ms == "unknown_merchant":
            add("MERCHANT_SIGNATURE", name, not policy.require_merchant_signature,
                "The merchant or this receiving address is not in the guard's merchant directory",
                "block" if policy.require_merchant_signature else "info")
        else:
            reason = {"invalid": "The HSP order differs from the agreed terms",
                      "hash_mismatch": "The order's contents changed (possible tampering)",
                      "expired": "The merchant's order authorization expired"}.get(ms, ms)
            add("MERCHANT_SIGNATURE", name, False, reason)

    # 5. expiry
    if intent.kind == "payment":
        if intent.cart_expiry is None:
            add("CART_EXPIRED", "Expiry time", False, "cart_expiry is missing")
        else:
            remaining = (intent.cart_expiry - ctx.now).total_seconds()
            if remaining <= 0:
                add("CART_EXPIRED", "Expiry time", False, f"Cart Mandate expired {int(-remaining)}s ago")
            else:
                add("CART_EXPIRED", "Expiry time", True, f"Expires in {int(remaining)}s")
                add("CART_EXPIRING", "Minimum time left", remaining >= policy.min_remaining_sec,
                    f"{int(remaining)}s left (minimum {policy.min_remaining_sec}s)")
            start = intent.authorized_at or ctx.now
            ttl = (intent.cart_expiry - start).total_seconds()
            add("CART_TTL_TOO_LONG", "Maximum validity", ttl <= policy.max_cart_ttl_sec,
                f"Cart valid for {int(ttl)}s (maximum {policy.max_cart_ttl_sec}s)")

    # 6. limits
    max_tx = to_decimal(policy.max_per_tx_usd)
    add("PER_TX_LIMIT", "Per-transaction limit", amount <= max_tx, f"{_usd(amount)} / limit {_usd(max_tx)}")
    spent_24h = to_decimal(ctx.spent_24h_usd)
    daily = to_decimal(policy.daily_limit_usd)
    add("DAILY_LIMIT", "Daily limit", spent_24h + amount <= daily,
        f"24 h total {_usd(spent_24h)} + {_usd(amount)} / limit {_usd(daily)}")
    if policy.monthly_limit_usd:
        spent_30d = to_decimal(ctx.spent_30d_usd)
        monthly = to_decimal(policy.monthly_limit_usd)
        add("MONTHLY_LIMIT", "Monthly limit", spent_30d + amount <= monthly,
            f"30-day total {_usd(spent_30d)} + {_usd(amount)} / limit {_usd(monthly)}")
    if intent.scope_id:
        if ctx.scope_missing or ctx.scope is None:
            add("SCOPE_BUDGET", "Conversation budget", False, f"Budget scope {intent.scope_id} does not exist")
        else:
            s = ctx.scope
            lim = to_decimal(s.limit_usd)
            sp = to_decimal(s.spent_usd)
            add("SCOPE_BUDGET", f"Conversation budget ({s.label or s.scope_id})", sp + amount <= lim,
                f"Spent {_usd(sp)} + {_usd(amount)} / budget {_usd(lim)}")
            if s.expires_at is not None:
                add("SCOPE_EXPIRED", "Budget validity", s.expires_at > ctx.now,
                    "The budget scope has expired" if s.expires_at <= ctx.now else "Valid")

    # 7. velocity / duplicates
    add("VELOCITY", "Payment frequency", ctx.tx_in_window < policy.velocity_max_tx,
        f"Payments in the last {policy.velocity_window_sec}s: {ctx.tx_in_window} (max {policy.velocity_max_tx})")
    if intent.kind == "payment" and policy.block_duplicate_cart:
        add("DUPLICATE_CART", "Duplicate payment", not ctx.duplicate_cart,
            "This Cart Mandate has already been signed" if ctx.duplicate_cart else "New cart")

    # 8. purpose / transfer reference
    if policy.allowed_purposes:
        ok = (intent.purpose or "") in policy.allowed_purposes
        add("PURPOSE_NOT_ALLOWED", "Allowed purposes", ok,
            f"Purpose '{intent.purpose}' ({'allowed' if ok else 'allowed purposes: ' + ', '.join(policy.allowed_purposes)})")
    if intent.kind == "transfer":
        add("REFERENCE_CHECK", "Reference transaction check", bool(intent.reference_ok), intent.reference_detail or "")

    # 9. scope and method: skills / categories, payment channel, time window — payments only
    if intent.kind == "payment":
        action, rule = skill_action(policy, intent.agent_id, intent.category)
        what = intent.agent_name or intent.agent_id or "unknown item"
        where = f"{what} ({intent.category})" if intent.category else what
        src = (f"{'agent' if rule.match == 'agent' else 'category'} '{rule.value}' rule" if rule else "default rule")
        if action == "block":
            add("SKILL_RULE", "Agent scope", False, f"{where} — {src}: purchase blocked")
        elif action == "approval":
            add("SKILL_RULE", "Agent scope", False, f"{where} — {src}: pay after human approval", "approval")
        else:
            add("SKILL_RULE", "Agent scope", True, f"{where} — {src}: auto-pay allowed")
        if rule is not None and rule.max_per_tx_usd is not None:
            cap = to_decimal(rule.max_per_tx_usd)
            add("SKILL_LIMIT", "Per-agent transaction limit", amount <= cap, f"{_usd(amount)} / {src} limit {_usd(cap)}")
        if intent.channel and intent.channel in CHANNELS:
            ch = policy.channel_rules.get(intent.channel, "allow")
            name = CHANNELS[intent.channel]
            if ch == "block":
                add("CHANNEL_RULE", "Payment channel", False, f"Payments via {name} are blocked")
            elif ch == "approval":
                add("CHANNEL_RULE", "Payment channel", False, f"Payments via {name} need human approval", "approval")
            else:
                add("CHANNEL_RULE", "Payment channel", True, f"Payments via {name} are allowed")
        if policy.time_window is not None:
            tw = policy.time_window
            local = ctx.now.astimezone(timezone(timedelta(hours=tw.tz_offset_hours)))
            now_txt = f"now {WEEKDAYS_KO[local.weekday()]} {local:%H:%M}"
            if tw.contains(local):
                add("TIME_WINDOW", "Allowed hours", True, f"{tw.describe()} ({now_txt})")
            else:
                add("TIME_WINDOW", "Allowed hours", False, f"Outside allowed hours ({tw.describe()}) — {now_txt}",
                    "block" if tw.outside == "block" else "approval")

    # 10. seller credit — payments only, each rule only when the policy sets it
    if intent.kind == "payment":
        for c in seller_checks(policy, intent):
            checks.append(c)

    # 11. human approval threshold
    if policy.require_approval_over_usd is not None:
        thr = to_decimal(policy.require_approval_over_usd)
        add("APPROVAL_THRESHOLD", "Approval threshold", amount <= thr,
            f"{_usd(amount)} > approval threshold {_usd(thr)} — human approval required" if amount > thr
            else f"At or below the approval threshold {_usd(thr)}",
            "approval")

    violations = [c for c in checks if not c.ok and c.severity != "info"]
    blocking = [c for c in violations if c.severity == "block"]
    if blocking:
        result: Result = "deny"
        summary = "Blocked: " + "; ".join(f"{c.name} — {c.detail}" for c in blocking)
    elif violations:
        result = "approval_required"
        summary = "Awaiting approval: " + "; ".join(c.detail for c in violations)
    else:
        result = "allow"
        summary = f"Allowed: {_usd(amount)} → {intent.merchant_name or intent.pay_to}"
    return Decision(result=result, checks=checks, violations=violations, summary=summary)
