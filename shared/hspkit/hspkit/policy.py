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

Severity = Literal["block", "approval", "info"]
Result = Literal["allow", "deny", "approval_required"]
Action = Literal["allow", "approval", "block"]

# payment channels (who asked the wallet to pay) — the guard derives the channel from the trusted caller label
CHANNELS: dict[str, str] = {"chat": "대화형 에이전트", "mcp": "MCP 외부 에이전트", "openai": "OpenAI 호환 API",
                            "web": "웹", "api": "HTTP API"}
ACTION_LABEL: dict[str, str] = {"allow": "자동 결제", "approval": "사람 승인 후 결제", "block": "결제 금지"}
WEEKDAYS_KO = ("월", "화", "수", "목", "금", "토", "일")


def _money_or_none(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    d = to_decimal(v)
    if d < 0:
        raise ValueError("limits must be >= 0")
    return fmt_amount(d)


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
            d = "평일"
        elif days == [5, 6]:
            d = "주말"
        elif len(days) == 7:
            d = "매일"
        else:
            d = "·".join(WEEKDAYS_KO[i] for i in days)
        return f"{d} {self.start_hour:02d}:00~{self.end_hour:02d}:00"


class SpendPolicy(BaseModel):
    enabled: bool = True
    max_per_tx_usd: str = "1.00"
    daily_limit_usd: str = "20.00"
    monthly_limit_usd: str | None = None
    require_approval_over_usd: str | None = None
    allowed_recipients: list[str] = Field(default_factory=list)
    allowed_merchants: list[str] = Field(default_factory=list)
    blocked_recipients: list[str] = Field(default_factory=list)
    allowed_networks: list[str] = Field(default_factory=lambda: ["hashkey-testnet"])
    allowed_tokens: list[str] = Field(default_factory=lambda: ["USDC", "USDT"])
    min_remaining_sec: int = 20
    max_cart_ttl_sec: int = 3 * 3600
    max_signature_validity_sec: int = 300
    velocity_max_tx: int = 30
    velocity_window_sec: int = 60
    block_duplicate_cart: bool = True
    require_merchant_signature: bool = True
    allowed_purposes: list[str] = Field(default_factory=list)
    # scope (범위): which skills / categories the agent may buy, and how
    skill_rules: list[SkillRule] = Field(default_factory=list)
    default_skill_action: Action = "allow"
    # method (방식): which payment channels may spend, and when
    channel_rules: dict[str, Action] = Field(default_factory=dict)
    time_window: TimeWindow | None = None

    @field_validator("max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd")
    @classmethod
    def _money(cls, v: str | None) -> str | None:
        return _money_or_none(v)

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


def evaluate(policy: SpendPolicy, intent: PaymentIntent, ctx: GuardContext) -> Decision:
    checks: list[Check] = []

    def add(code: str, name: str, ok: bool, detail: str, severity: Severity = "block") -> None:
        checks.append(Check(code=code, name=name, ok=ok, severity=severity, detail=detail))

    amount = to_decimal(intent.amount_usd)
    pay_to = intent.pay_to.lower()

    # 0. kill switches
    add("WALLET_FROZEN", "지갑 동결", not ctx.wallet_frozen,
        "지갑이 동결되어 모든 서명이 차단됩니다" if ctx.wallet_frozen else "지갑 활성")
    add("POLICY_DISABLED", "정책 활성", policy.enabled,
        "정책이 비활성화되어 결제를 허용하지 않습니다" if not policy.enabled else "정책 활성")

    # 1. amount sanity
    add("AMOUNT_INVALID", "금액 유효성", amount > 0, f"결제 금액 {_usd(amount)}")
    if intent.kind == "payment":
        add("TOTAL_MISMATCH", "카트 금액 일관성", intent.totals_consistent,
            "표시 항목 합계와 결제 금액 일치" if intent.totals_consistent else "표시 항목 합계와 서명 금액이 다릅니다")

    # 2. network / token
    add("NETWORK_NOT_ALLOWED", "허용 네트워크", intent.network in policy.allowed_networks,
        f"{intent.network} ({'허용' if intent.network in policy.allowed_networks else '허용 목록에 없음'})")
    tok_ok = intent.token.upper() in {t.upper() for t in policy.allowed_tokens}
    add("TOKEN_NOT_ALLOWED", "허용 토큰", tok_ok, f"{intent.token} ({'허용' if tok_ok else '허용 목록에 없음'})")

    # 3. recipient
    blocked = pay_to in policy.blocked_recipients
    add("RECIPIENT_BLOCKED", "차단 수신자", not blocked,
        f"수신 주소 {intent.pay_to} 는 차단 목록에 있습니다" if blocked else "차단 목록 아님")
    allowed_by_addr = pay_to in policy.allowed_recipients
    allowed_by_merchant = False
    merchant_note = ""
    if intent.merchant_name and intent.merchant_name in policy.allowed_merchants:
        registered = [a.lower() for a in ctx.merchant_addresses.get(intent.merchant_name, [])]
        if pay_to in registered:
            allowed_by_merchant = True
        else:
            merchant_note = f" — '{intent.merchant_name}'은(는) 허용 가맹점이지만 등록된 수신 주소가 아닙니다"
    rec_ok = allowed_by_addr or allowed_by_merchant
    add("RECIPIENT_NOT_ALLOWED", "허용 수신자", rec_ok,
        (f"수신자 {intent.merchant_name or ''} {intent.pay_to} 허용" if rec_ok
         else f"수신자 {intent.merchant_name or '?'} {intent.pay_to} 은(는) 허용 수신자가 아닙니다{merchant_note}"))

    # 4. merchant authorization (Cart Mandate JWT)
    if intent.kind == "payment":
        ms = intent.merchant_signature
        if ms == "valid":
            add("MERCHANT_SIGNATURE", "가맹점 서명(JWT)", True, "ES256K 서명·cart_hash 검증 통과")
        elif ms == "unknown_merchant":
            add("MERCHANT_SIGNATURE", "가맹점 서명(JWT)", not policy.require_merchant_signature,
                "가맹점 공개키를 알 수 없어 Cart Mandate 서명을 검증하지 못했습니다",
                "block" if policy.require_merchant_signature else "info")
        else:
            reason = {"invalid": "서명 검증 실패", "hash_mismatch": "cart_hash 불일치(카트 변조 의심)",
                      "expired": "merchant_authorization 만료"}.get(ms, ms)
            add("MERCHANT_SIGNATURE", "가맹점 서명(JWT)", False, reason)

    # 5. expiry
    if intent.kind == "payment":
        if intent.cart_expiry is None:
            add("CART_EXPIRED", "만료 시간", False, "cart_expiry 가 없습니다")
        else:
            remaining = (intent.cart_expiry - ctx.now).total_seconds()
            if remaining <= 0:
                add("CART_EXPIRED", "만료 시간", False, f"Cart Mandate 가 {int(-remaining)}초 전에 만료되었습니다")
            else:
                add("CART_EXPIRED", "만료 시간", True, f"만료까지 {int(remaining)}초")
                add("CART_EXPIRING", "최소 잔여 유효시간", remaining >= policy.min_remaining_sec,
                    f"잔여 {int(remaining)}초 (최소 {policy.min_remaining_sec}초)")
            start = intent.authorized_at or ctx.now
            ttl = (intent.cart_expiry - start).total_seconds()
            add("CART_TTL_TOO_LONG", "최대 유효기간", ttl <= policy.max_cart_ttl_sec,
                f"카트 유효기간 {int(ttl)}초 (최대 {policy.max_cart_ttl_sec}초)")

    # 6. limits
    max_tx = to_decimal(policy.max_per_tx_usd)
    add("PER_TX_LIMIT", "건당 한도", amount <= max_tx, f"{_usd(amount)} / 한도 {_usd(max_tx)}")
    spent_24h = to_decimal(ctx.spent_24h_usd)
    daily = to_decimal(policy.daily_limit_usd)
    add("DAILY_LIMIT", "일일 한도", spent_24h + amount <= daily,
        f"24시간 누적 {_usd(spent_24h)} + {_usd(amount)} / 한도 {_usd(daily)}")
    if policy.monthly_limit_usd:
        spent_30d = to_decimal(ctx.spent_30d_usd)
        monthly = to_decimal(policy.monthly_limit_usd)
        add("MONTHLY_LIMIT", "월 한도", spent_30d + amount <= monthly,
            f"30일 누적 {_usd(spent_30d)} + {_usd(amount)} / 한도 {_usd(monthly)}")
    if intent.scope_id:
        if ctx.scope_missing or ctx.scope is None:
            add("SCOPE_BUDGET", "세션 예산", False, f"예산 범위 {intent.scope_id} 가 없습니다")
        else:
            s = ctx.scope
            lim = to_decimal(s.limit_usd)
            sp = to_decimal(s.spent_usd)
            add("SCOPE_BUDGET", f"세션 예산({s.label or s.scope_id})", sp + amount <= lim,
                f"누적 {_usd(sp)} + {_usd(amount)} / 예산 {_usd(lim)}")
            if s.expires_at is not None:
                add("SCOPE_EXPIRED", "예산 유효기간", s.expires_at > ctx.now,
                    "예산 범위가 만료되었습니다" if s.expires_at <= ctx.now else "유효")

    # 7. velocity / duplicates
    add("VELOCITY", "결제 빈도", ctx.tx_in_window < policy.velocity_max_tx,
        f"최근 {policy.velocity_window_sec}초 {ctx.tx_in_window}건 (최대 {policy.velocity_max_tx}건)")
    if intent.kind == "payment" and policy.block_duplicate_cart:
        add("DUPLICATE_CART", "중복 결제", not ctx.duplicate_cart,
            "이미 서명한 Cart Mandate 입니다" if ctx.duplicate_cart else "신규 카트")

    # 8. purpose / transfer reference
    if policy.allowed_purposes:
        ok = (intent.purpose or "") in policy.allowed_purposes
        add("PURPOSE_NOT_ALLOWED", "허용 용도", ok,
            f"용도 '{intent.purpose}' ({'허용' if ok else '허용 용도: ' + ', '.join(policy.allowed_purposes)})")
    if intent.kind == "transfer":
        add("REFERENCE_CHECK", "근거 거래 검증", bool(intent.reference_ok), intent.reference_detail or "")

    # 9. scope (범위) and method (방식): skills / categories, payment channel, time window — payments only
    if intent.kind == "payment":
        action, rule = skill_action(policy, intent.agent_id, intent.category)
        what = intent.agent_name or intent.agent_id or "알 수 없는 상품"
        where = f"{what}({intent.category})" if intent.category else what
        src = (f"{'에이전트' if rule.match == 'agent' else '카테고리'} '{rule.value}' 규칙" if rule else "기본 규칙")
        if action == "block":
            add("SKILL_RULE", "스킬 범위", False, f"{where} — {src}: 구매 금지")
        elif action == "approval":
            add("SKILL_RULE", "스킬 범위", False, f"{where} — {src}: 사람 승인 후 결제", "approval")
        else:
            add("SKILL_RULE", "스킬 범위", True, f"{where} — {src}: 자동 결제 허용")
        if rule is not None and rule.max_per_tx_usd is not None:
            cap = to_decimal(rule.max_per_tx_usd)
            add("SKILL_LIMIT", "스킬별 건당 한도", amount <= cap, f"{_usd(amount)} / {src} 한도 {_usd(cap)}")
        if intent.channel and intent.channel in CHANNELS:
            ch = policy.channel_rules.get(intent.channel, "allow")
            name = CHANNELS[intent.channel]
            if ch == "block":
                add("CHANNEL_RULE", "결제 경로", False, f"{name} 경로의 결제는 금지되어 있습니다")
            elif ch == "approval":
                add("CHANNEL_RULE", "결제 경로", False, f"{name} 경로의 결제는 사람 승인이 필요합니다", "approval")
            else:
                add("CHANNEL_RULE", "결제 경로", True, f"{name} 경로 허용")
        if policy.time_window is not None:
            tw = policy.time_window
            local = ctx.now.astimezone(timezone(timedelta(hours=tw.tz_offset_hours)))
            now_txt = f"지금 {WEEKDAYS_KO[local.weekday()]} {local:%H:%M}"
            if tw.contains(local):
                add("TIME_WINDOW", "허용 시간대", True, f"{tw.describe()} ({now_txt})")
            else:
                add("TIME_WINDOW", "허용 시간대", False, f"허용 시간대({tw.describe()}) 밖 — {now_txt}",
                    "block" if tw.outside == "block" else "approval")

    # 10. human approval threshold
    if policy.require_approval_over_usd is not None:
        thr = to_decimal(policy.require_approval_over_usd)
        add("APPROVAL_THRESHOLD", "승인 필요 금액", amount <= thr,
            f"{_usd(amount)} > 승인 기준 {_usd(thr)} — 사람 승인 필요" if amount > thr else f"승인 기준 {_usd(thr)} 이하",
            "approval")

    violations = [c for c in checks if not c.ok and c.severity != "info"]
    blocking = [c for c in violations if c.severity == "block"]
    if blocking:
        result: Result = "deny"
        summary = "차단: " + "; ".join(f"{c.name} — {c.detail}" for c in blocking)
    elif violations:
        result = "approval_required"
        summary = "승인 대기: " + "; ".join(c.detail for c in violations)
    else:
        result = "allow"
        summary = f"허용: {_usd(amount)} → {intent.merchant_name or intent.pay_to}"
    return Decision(result=result, checks=checks, violations=violations, summary=summary)
