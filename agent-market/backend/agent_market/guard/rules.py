"""Rule catalogue and channel labels for the Spend Guard built into the conversational agent.

The rules themselves are evaluated by ``hspkit.policy.evaluate`` (pure engine); this catalogue only describes them
for the UI and docs (what each check does and which ``SpendPolicy`` fields tune it).
"""
from __future__ import annotations

from typing import Any

# code, name, group, severity, applies_to, policy_fields, description
_RULES: list[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...], str]] = [
    ("WALLET_FROZEN", "지갑 동결", "통제", "block", ("payment", "transfer"), (),
     "킬 스위치입니다. 지갑을 동결하면 모든 결제 서명을 거부합니다."),
    ("POLICY_DISABLED", "정책 활성", "통제", "block", ("payment", "transfer"), ("enabled",),
     "정책을 끄면 어떤 결제도 허용하지 않습니다."),
    ("AMOUNT_INVALID", "금액 유효성", "무결성", "block", ("payment", "transfer"), (),
     "0 이하 금액에는 서명하지 않습니다."),
    ("TOTAL_MISMATCH", "카트 금액 일관성", "무결성", "block", ("payment",), (),
     "카트 표시 항목의 합계와 서명할 금액이 같아야 합니다."),
    ("MERCHANT_SIGNATURE", "가맹점 서명(JWT)", "무결성", "block", ("payment",), ("require_merchant_signature",),
     "Cart Mandate의 ES256K 서명과 cart_hash를 가맹점 공개키로 검증합니다."),
    ("NETWORK_NOT_ALLOWED", "허용 네트워크", "자산", "block", ("payment", "transfer"), ("allowed_networks",),
     "허용 목록에 있는 네트워크로만 결제합니다."),
    ("TOKEN_NOT_ALLOWED", "허용 토큰", "자산", "block", ("payment", "transfer"), ("allowed_tokens",),
     "허용 목록에 있는 토큰으로만 결제합니다."),
    ("RECIPIENT_BLOCKED", "차단 수신자", "수신자", "block", ("payment", "transfer"), ("blocked_recipients",),
     "차단 목록에 있는 주소로는 보내지 않습니다."),
    ("RECIPIENT_NOT_ALLOWED", "허용 수신자", "수신자", "block", ("payment", "transfer"),
     ("allowed_merchants", "allowed_recipients"),
     "허용 가맹점의 등록된 수신 주소(pay_to)나 허용 주소로만 보냅니다."),
    ("CART_EXPIRED", "만료 시간", "만료", "block", ("payment",), (),
     "만료된 Cart Mandate에는 서명하지 않습니다."),
    ("CART_EXPIRING", "최소 잔여 유효시간", "만료", "block", ("payment",), ("min_remaining_sec",),
     "만료가 임박한 카트는 거부합니다."),
    ("CART_TTL_TOO_LONG", "최대 유효기간", "만료", "block", ("payment",), ("max_cart_ttl_sec",),
     "유효기간이 지나치게 긴 카트는 거부합니다."),
    ("PER_TX_LIMIT", "건당 한도", "한도", "block", ("payment", "transfer"), ("max_per_tx_usd",),
     "한 번에 결제할 수 있는 최대 금액입니다."),
    ("DAILY_LIMIT", "일일 한도", "한도", "block", ("payment", "transfer"), ("daily_limit_usd",),
     "최근 24시간 누적 결제 한도입니다."),
    ("MONTHLY_LIMIT", "월 한도", "한도", "block", ("payment", "transfer"), ("monthly_limit_usd",),
     "최근 30일 누적 결제 한도입니다(설정한 경우에만 검사)."),
    ("SCOPE_BUDGET", "세션 예산", "한도", "block", ("payment",), (),
     "대화마다 만든 예산 범위(scope)를 넘는 결제를 막습니다."),
    ("SCOPE_EXPIRED", "예산 유효기간", "한도", "block", ("payment",), (),
     "만료된 예산 범위로는 결제하지 않습니다."),
    ("VELOCITY", "결제 빈도", "행위", "block", ("payment", "transfer"), ("velocity_max_tx", "velocity_window_sec"),
     "짧은 시간에 결제가 몰리면(에이전트 루프 폭주) 막습니다."),
    ("DUPLICATE_CART", "중복 결제", "행위", "block", ("payment",), ("block_duplicate_cart",),
     "같은 Cart Mandate에 두 번 서명하지 않습니다."),
    ("FLOW_CONSUMED", "결제 상태", "행위", "block", ("payment",), (),
     "이미 결제된 카트에는 다시 서명하지 않습니다."),
    ("PURPOSE_NOT_ALLOWED", "허용 용도", "treasury", "block", ("transfer",), ("allowed_purposes",),
     "treasury 이체는 환불·정산·지급 용도만 허용합니다."),
    ("REFERENCE_CHECK", "근거 거래 검증", "treasury", "block", ("transfer",), (),
     "환불은 원거래의 지불자·수취인·금액과 맞아야 합니다."),
    ("SKILL_RULE", "스킬 범위", "범위", "block", ("payment",), ("skill_rules", "default_skill_action"),
     "무엇을 살 수 있는지 정합니다. 에이전트·카테고리별로 자동 결제, 사람 승인, 구매 금지 중 하나를 고릅니다. 에이전트 규칙이 카테고리 규칙보다 우선합니다."),
    ("SKILL_LIMIT", "스킬별 건당 한도", "범위", "block", ("payment",), ("skill_rules",),
     "특정 에이전트·카테고리에만 더 낮은 건당 한도를 둡니다."),
    ("CHANNEL_RULE", "결제 경로", "방식", "block", ("payment",), ("channel_rules",),
     "어느 경로의 결제를 허용할지 정합니다(대화형 에이전트, MCP 외부 에이전트, OpenAI API, 웹, HTTP API). 경로마다 허용, 승인, 금지를 고릅니다."),
    ("TIME_WINDOW", "허용 시간대", "방식", "block", ("payment",), ("time_window",),
     "정해진 요일·시간(기본 KST)에만 결제합니다. 시간대 밖의 결제는 막거나 사람 승인으로 돌립니다."),
    ("APPROVAL_THRESHOLD", "승인 필요 금액", "승인", "approval", ("payment", "transfer"), ("require_approval_over_usd",),
     "기준 금액을 넘는 결제는 사람이 승인해야 서명합니다."),
]

RULES: list[dict[str, Any]] = [
    {"code": c, "name": n, "group": g, "severity": s, "applies_to": list(a), "policy_fields": list(f), "description": d}
    for c, n, g, s, a, f, d in _RULES
]
RULE_NAMES: dict[str, str] = {r["code"]: r["name"] for r in RULES}

CHANNELS: dict[str, str] = {
    "chat": "대화형 에이전트",
    "mcp": "MCP (외부 에이전트)",
    "openai": "OpenAI 호환 API",
    "web": "웹",
    "api": "HTTP API",
    "system": "시스템",
}


def channel_of(agent: str | None) -> str:
    """Decision ``agent`` label (``chat:demo``, ``mcp:demo``…) → channel id."""
    if not agent:
        return "system"
    return agent.split(":", 1)[0] or "api"


def channel_label(channel: str) -> str:
    return CHANNELS.get(channel, channel)
