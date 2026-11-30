"""Spend policy studio: natural-language policy drafts, human-readable diffs and policy previews.

A person describes the policy in Korean ("하루 3달러, 이미지는 매번 승인, MCP 결제는 금지"). gemma4 turns the text into a
*patch* over the current policy (JSON mode); the patch is validated against ``SpendPolicy`` and the live catalogue.
Without the model (or when its answer is unusable) a deterministic Korean rule parser builds the patch instead.

Nothing is applied here. The page shows the draft, the field-by-field diff and a simulation of representative
purchases; a human then applies it with ``PUT /api/v1/me/policy`` (human-only, CSRF on cookie sessions).
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import timedelta, timezone
from typing import Any

from hspkit.canonical import fmt_amount, to_decimal
from hspkit.llm import LlmClient
from hspkit.policy import (
    ACTION_LABEL,
    CHANNELS,
    WEEKDAYS_KO,
    GuardContext,
    PaymentIntent,
    SpendPolicy,
    TimeWindow,
    evaluate,
    skill_action,
)
from pydantic import ValidationError

from .pricing import price_list, quote

log = logging.getLogger("agent_market.policy_nl")

ACTIONS = ("allow", "approval", "block")
SCALAR_KEYS = ("enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd",
               "default_skill_action", "velocity_max_tx", "velocity_window_sec")
PATCH_KEYS = set(SCALAR_KEYS) | {"allowed_tokens", "skill_rules_set", "skill_rules_remove", "skill_rules_clear",
                                 "channel_rules", "time_window"}
KNOWN_TOKENS = ("USDC", "USDT")

EXAMPLES = [
    "하루 3달러, 건당 0.5달러까지만 쓰게 해줘",
    "이미지 생성은 매번 내 승인을 받고, 번역·검색은 자동으로 결제해",
    "외부 MCP 에이전트는 결제 금지, OpenAI API는 승인 받고 결제",
    "평일 9시부터 18시까지만 결제하고 그 외 시간은 승인 받아",
    "USDC로만 결제하고 0.1달러 넘는 결제는 승인 받아",
    "이미지와 번역만 쓰게 하고 나머지 스킬은 금지",
]


class DraftError(ValueError):
    pass


# ====================================================================== catalogue
def catalog(db: Any) -> dict[str, Any]:
    """Active skills with representative prices (fee included) and categories, from the market database."""
    agents = []
    for a in db.query("SELECT a.*, p.name AS provider_name FROM agents a LEFT JOIN providers p ON p.id = a.provider_id "
                      "WHERE a.status = 'active' ORDER BY a.featured DESC, a.category, a.name"):
        pricing = json.loads(a["pricing"])
        samples: list[dict[str, str]] = []
        if pricing.get("model") == "tiered":
            samples = [{"label": r["label"], "amount": r["total"]} for r in price_list(pricing, a["fee_rate"])]
        else:
            try:
                sample_input = json.loads(a.get("sample_input") or "{}") or {}
                q = quote(pricing, a["fee_rate"], sample_input if isinstance(sample_input, dict) else {})
                samples = [{"label": "예시 입력 1회", "amount": q["total"]}]
            except Exception:  # noqa: BLE001 - catalogue rows are already validated; keep the page alive
                samples = [{"label": r["label"], "amount": r["total"]} for r in price_list(pricing, a["fee_rate"])][:1]
        agents.append({"id": a["id"], "name": a["name"], "category": a["category"] or "기타",
                       "provider": a.get("provider_name"), "icon": a.get("icon"), "samples": samples})
    cats: dict[str, dict[str, Any]] = {}
    for a in agents:
        c = cats.setdefault(a["category"], {"name": a["category"], "agents": []})
        c["agents"].append(a["id"])
    return {"agents": agents, "categories": sorted(cats.values(), key=lambda c: (-len(c["agents"]), c["name"]))}


def _norm_target(match: str, value: str, cat: dict[str, Any]) -> tuple[str, str] | None:
    v = (value or "").strip()
    if not v:
        return None
    low = v.lower()
    agents = cat["agents"]
    if match == "agent":
        for a in agents:
            if a["id"].lower() == low or a["name"].lower() == low:
                return "agent", a["id"]
        for a in agents:  # partial name ("이미지 생성" → image-gen)
            if low in a["name"].lower():
                return "agent", a["id"]
        return None
    for c in cat["categories"]:
        if c["name"].lower() == low:
            return "category", c["name"]
    # a category value that is really an agent ("image-gen") → agent rule
    for a in agents:
        if a["id"].lower() == low:
            return "agent", a["id"]
    return None


# ====================================================================== patch → policy
# key names a model tends to use instead of the patch vocabulary
ALIASES = {"skill_rules": "skill_rules_set", "skill_rule": "skill_rules_set", "rules": "skill_rules_set",
           "add_skill_rules": "skill_rules_set", "remove_skill_rules": "skill_rules_remove",
           "channels": "channel_rules", "channel_rule": "channel_rules", "tokens": "allowed_tokens",
           "per_tx_usd": "max_per_tx_usd", "daily_usd": "daily_limit_usd", "monthly_usd": "monthly_limit_usd",
           "approval_over_usd": "require_approval_over_usd"}


def _canonical(patch: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in patch.items():
        key = ALIASES.get(k, k)
        if key == "skill_rules_set" and isinstance(v, dict):
            v = [v]
        if key in out and isinstance(out[key], list) and isinstance(v, list):
            out[key] = out[key] + v
        else:
            out[key] = v
    return out


def apply_patch(base: SpendPolicy, patch: dict[str, Any], cat: dict[str, Any]) -> tuple[SpendPolicy, list[str]]:
    """Merge a draft patch into ``base``; returns the validated policy and notes about anything ignored."""
    notes: list[str] = []
    patch = _canonical(patch)
    d = base.model_dump()
    for k in patch:
        if k not in PATCH_KEYS:
            notes.append(f"알 수 없는 항목 '{k}' 은(는) 무시했습니다")
    for k in SCALAR_KEYS:
        if k in patch:
            v = patch[k]
            if k == "default_skill_action" and v not in ACTIONS:
                notes.append(f"기본 동작 '{v}' 은(는) 지원하지 않아 무시했습니다")
                continue
            d[k] = v
    if "allowed_tokens" in patch:
        toks = [str(t).upper().strip() for t in patch["allowed_tokens"] or []]
        toks = [t for t in dict.fromkeys(toks) if t in KNOWN_TOKENS]
        if toks:
            d["allowed_tokens"] = toks
        else:
            notes.append("결제 토큰은 USDC·USDT 중에서 골라야 해서 토큰 설정은 바꾸지 않았습니다")
    rules = [] if patch.get("skill_rules_clear") else list(d.get("skill_rules") or [])
    for r in patch.get("skill_rules_remove") or []:
        t = _norm_target(str(r.get("match") or "category"), str(r.get("value") or ""), cat)
        if t:
            rules = [x for x in rules if (x["match"], x["value"].lower()) != (t[0], t[1].lower())]
    for r in patch.get("skill_rules_set") or []:
        t = _norm_target(str(r.get("match") or "category"), str(r.get("value") or ""), cat)
        if not t:
            notes.append(f"마켓에 없는 {('에이전트' if r.get('match') == 'agent' else '카테고리')} "
                         f"'{r.get('value')}' 규칙은 무시했습니다")
            continue
        action = r.get("action") if r.get("action") in ACTIONS else "allow"
        rules = [x for x in rules if (x["match"], x["value"].lower()) != (t[0], t[1].lower())]
        rules.append({"match": t[0], "value": t[1], "action": action, "max_per_tx_usd": r.get("max_per_tx_usd")})
    d["skill_rules"] = rules
    if "channel_rules" in patch:
        ch = dict(d.get("channel_rules") or {})
        for k, v in (patch["channel_rules"] or {}).items():
            if k not in CHANNELS or v not in ACTIONS:
                notes.append(f"결제 경로 규칙 '{k}: {v}' 은(는) 무시했습니다")
                continue
            if v == "allow":
                ch.pop(k, None)
            else:
                ch[k] = v
        d["channel_rules"] = ch
    if "time_window" in patch:
        tw = patch["time_window"]
        d["time_window"] = None if tw is None else {**TimeWindow().model_dump(), **(d.get("time_window") or {}), **tw}
    try:
        return SpendPolicy(**d), notes
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:3])
        raise DraftError(f"정책 값이 올바르지 않습니다 — {msgs}") from e


# ====================================================================== human-readable policy
def _money(v: str | None, none: str = "없음") -> str:
    return f"${v}" if v not in (None, "") else none


def _agent_name(cat: dict[str, Any] | None, aid: str) -> str:
    for a in (cat or {}).get("agents") or []:
        if a["id"] == aid:
            return a["name"]
    return aid


def rule_text(r: dict[str, Any], cat: dict[str, Any] | None = None) -> str:
    target = _agent_name(cat, r["value"]) if r["match"] == "agent" else f"{r['value']} 카테고리"
    cap = f" (건당 ${r['max_per_tx_usd']}까지)" if r.get("max_per_tx_usd") else ""
    return f"{target}: {ACTION_LABEL.get(r['action'], r['action'])}{cap}"


def window_text(tw: dict[str, Any] | None) -> str:
    if not tw:
        return "제한 없음"
    t = TimeWindow(**tw)
    return f"{t.describe()} (밖에서는 {'사람 승인' if t.outside == 'approval' else '차단'})"


def describe(policy: SpendPolicy | dict[str, Any], cat: dict[str, Any] | None = None) -> list[str]:
    """Korean one-liners for the page summary, the chat agent's prompt and its guard-status answer."""
    p = policy if isinstance(policy, SpendPolicy) else SpendPolicy(**policy)
    out = [f"한도: 건당 ${p.max_per_tx_usd} · 일일 ${p.daily_limit_usd}"
           + (f" · 월 ${p.monthly_limit_usd}" if p.monthly_limit_usd else "")]
    thr = p.require_approval_over_usd
    out.append("승인: " + ("없음 (한도 안에서 자동 결제)" if thr is None else "모든 결제" if to_decimal(thr) == 0
                          else f"${thr} 초과 결제는 사람 승인"))
    rules = [rule_text(r.model_dump(), cat) for r in p.skill_rules]
    out.append(f"스킬 범위: 기본 {ACTION_LABEL[p.default_skill_action]}" + (" · " + " · ".join(rules) if rules else ""))
    ch = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in p.channel_rules.items()]
    out.append("결제 경로: " + (" · ".join(ch) if ch else "모든 경로 허용"))
    out.append("시간대: " + window_text(p.time_window.model_dump() if p.time_window else None))
    out.append("결제 토큰: " + ", ".join(p.allowed_tokens))
    if not p.enabled:
        out.insert(0, "정책 꺼짐: 모든 결제를 막습니다")
    return out


def changes(before: SpendPolicy, after: SpendPolicy, cat: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Field-by-field diff in plain Korean."""
    out: list[dict[str, str]] = []

    def add(field: str, label: str, a: str, b: str) -> None:
        if a != b:
            out.append({"field": field, "label": label, "before": a, "after": b})

    add("enabled", "정책", "켜짐" if before.enabled else "꺼짐", "켜짐" if after.enabled else "꺼짐")
    add("max_per_tx_usd", "건당 한도", _money(before.max_per_tx_usd), _money(after.max_per_tx_usd))
    add("daily_limit_usd", "일일 한도", _money(before.daily_limit_usd), _money(after.daily_limit_usd))
    add("monthly_limit_usd", "월 한도", _money(before.monthly_limit_usd), _money(after.monthly_limit_usd))

    def thr(p: SpendPolicy) -> str:
        t = p.require_approval_over_usd
        return "없음" if t is None else "모든 결제" if to_decimal(t) == 0 else f"${t} 초과"

    add("require_approval_over_usd", "사람 승인", thr(before), thr(after))
    add("default_skill_action", "규칙 없는 스킬", ACTION_LABEL[before.default_skill_action],
        ACTION_LABEL[after.default_skill_action])
    rb = [rule_text(r.model_dump(), cat) for r in before.skill_rules]
    ra = [rule_text(r.model_dump(), cat) for r in after.skill_rules]
    add("skill_rules", "스킬·카테고리 규칙", " · ".join(rb) or "없음", " · ".join(ra) or "없음")
    cb = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in sorted(before.channel_rules.items())]
    ca = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in sorted(after.channel_rules.items())]
    add("channel_rules", "결제 경로", " · ".join(cb) or "모두 허용", " · ".join(ca) or "모두 허용")
    add("time_window", "허용 시간대", window_text(before.time_window.model_dump() if before.time_window else None),
        window_text(after.time_window.model_dump() if after.time_window else None))
    add("allowed_tokens", "결제 토큰", ", ".join(before.allowed_tokens), ", ".join(after.allowed_tokens))
    add("velocity", "결제 빈도", f"{before.velocity_window_sec}초에 {before.velocity_max_tx}건",
        f"{after.velocity_window_sec}초에 {after.velocity_max_tx}건")
    return out


# ====================================================================== rule-based Korean parser (fallback)
_AMOUNT = re.compile(r"\$\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(달러|불|usd|\$|센트|cents?)", re.I)
_BLOCK = re.compile(r"금지|막아|막고|막아줘|차단|못\s*하게|못하게|쓰지\s*마|쓰지\s*못|사용\s*안|하지\s*마|불가|안\s*돼|제외|끊어|사지\s*마")
_APPROVE = re.compile(r"승인|허락|확인\s*받|물어|컨펌")
_AUTO = re.compile(r"자동|바로|그냥|허용|마음대로|자유롭게|알아서|승인\s*없이|승인\s*안\s*받")
_ONLY = re.compile(r"만\s*(?:쓰|사용|허용|결제|살|사게|하게|되게|가능)|에서만|으로만|로만")
_FILLER = re.compile(r"^(결제|결제해|결제해줘|결제하|해|해줘|해주세요|하세요|주세요|부탁해|부탁합니다|하자|할게)$")
_REST = re.compile(r"나머지|그\s*외|그\s*밖|기타|다른\s*(?:스킬|에이전트|건|것)")
_CHANNEL_WORDS: dict[str, re.Pattern[str]] = {
    "mcp": re.compile(r"mcp|외부\s*에이전트|클로드|claude", re.I),
    "openai": re.compile(r"openai|오픈\s*ai|오픈에이아이|sdk", re.I),
    "chat": re.compile(r"대화형|채팅|챗봇|대화\s*에이전트"),
    "web": re.compile(r"웹|브라우저|화면에서"),
    "api": re.compile(r"http\s*api|rest\s*api", re.I),
}
_SYNONYMS: dict[str, tuple[str, list[str]]] = {  # word → (match, values)
    "번역": ("agent", ["translator", "translator-lite"]),
    "요약": ("agent", ["summarizer"]),
    "스케치": ("agent", ["sketch-image"]),
    "그림": ("category", ["이미지"]),
    "사진": ("category", ["이미지"]),
    "이미지": ("category", ["이미지"]),
    "검색": ("category", ["검색"]),
    "단위": ("agent", ["unit-converter"]),
    "통계": ("agent", ["word-stats"]),
}


def _amounts(text: str) -> list[str]:
    out = []
    for m in _AMOUNT.finditer(text):
        if m.group(1):
            out.append(fmt_amount(to_decimal(m.group(1))))
        else:
            v = to_decimal(m.group(2))
            if m.group(3).lower().startswith(("센트", "cent")):
                v = v / 100
            out.append(fmt_amount(v))
    return out


def _skill_targets(clause: str, cat: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def add(t: tuple[str, str] | None) -> None:
        if not t or t in found:
            return
        if t[0] == "category" and any(f[0] == "agent" and _cat_of(cat, f[1]) == t[1] for f in found):
            return  # "스케치 이미지는 금지" names one image agent, not the whole image category
        found.append(t)

    low = clause.lower()
    for a in cat["agents"]:
        name = a["name"].lower().split(" (")[0]
        if a["id"].lower() in low or (len(name) >= 4 and name in low):
            add(("agent", a["id"]))
    for word, (match, values) in _SYNONYMS.items():
        if word in clause:
            for v in values:
                add(_norm_target(match, v, cat))
    for c in cat["categories"]:
        if c["name"] in clause:
            add(("category", c["name"]))
    return found


def _cat_of(cat: dict[str, Any], aid: str) -> str | None:
    return next((a["category"] for a in cat["agents"] if a["id"] == aid), None)


def _hours(clause: str) -> tuple[int, int] | None:
    def h(word: str, ampm: str | None) -> int:
        v = int(word)
        if ampm in ("오후", "저녁", "밤") and v < 12:
            v += 12
        return v

    m = re.search(r"(오전|오후|저녁|밤|아침)?\s*(\d{1,2})\s*시\s*(?:부터|~|-|에서)\s*(오전|오후|저녁|밤|아침)?\s*(\d{1,2})\s*시",
                  clause)
    if m:
        return h(m.group(2), m.group(1)) % 24, h(m.group(4), m.group(3) or m.group(1)) or 24
    if "업무 시간" in clause or "근무 시간" in clause:
        return 9, 18
    return None


def _weekdays(clause: str) -> list[int] | None:
    if "평일" in clause or re.search(r"월\s*[~\-]\s*금", clause):
        return [0, 1, 2, 3, 4]
    if "주말" in clause:
        return [5, 6]
    if "매일" in clause:
        return [0, 1, 2, 3, 4, 5, 6]
    return None


def _action(clause: str) -> str | None:
    if _BLOCK.search(clause):
        return "block"
    if _AUTO.search(clause):
        return "allow"
    if _APPROVE.search(clause):
        return "approval"
    return None


def rule_parse(text: str, cat: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Deterministic Korean parser for the common policy sentences (used without the model)."""
    patch: dict[str, Any] = {}
    notes: list[str] = []
    norm = text.replace("최고", "최대").replace(" ", " ")
    clauses = [c.strip() for c in re.split(r"(?<!\d)\.(?!\d)|[\n;!?]|,|，|\s그리고\s|\s또\s|(?<=[가-힣])고\s+(?=[가-힣A-Za-z])", norm)
               if c and c.strip()]
    for clause in clauses:
        if len(clause) <= 2 or _FILLER.match(clause):
            continue
        used = False
        amts = _amounts(clause)
        act = _action(clause)
        low = clause.lower()
        # ---- tokens
        toks = [t for t in KNOWN_TOKENS if t.lower() in low]
        if toks and (_ONLY.search(clause) or "만" in clause):
            patch["allowed_tokens"] = toks
            used = True
        elif len(toks) == 2:
            patch["allowed_tokens"] = toks
            used = True
        # ---- kill switch
        if re.search(r"(모든|전체)\s*결제\s*(중지|멈|정지|끄|막)", clause):
            patch["enabled"] = False
            notes.append("모든 결제를 멈추려면 정책을 끕니다. 급할 때는 지출 가드의 킬 스위치(지갑 동결)가 더 빠릅니다")
            continue
        if re.search(r"결제\s*(재개|다시\s*허용)|정책\s*(켜|활성)", clause):
            patch["enabled"] = True
            used = True
        # ---- time window
        hrs, days = _hours(clause), _weekdays(clause)
        if hrs or (days and re.search(r"결제|사용|쓰|에만", clause)):
            start, end = hrs or (0, 24)
            if days and not hrs and act == "block" and not _ONLY.search(clause):
                days = [d for d in range(7) if d not in days]  # "주말에는 결제 금지" → allow Mon-Fri
            tw: dict[str, Any] = {"start_hour": start, "end_hour": end, "weekdays": days or [0, 1, 2, 3, 4, 5, 6]}
            if hrs and act == "block" and not _ONLY.search(clause) and "까지만" not in clause:
                tw["start_hour"], tw["end_hour"] = end % 24, start or 24  # "밤 10시~아침 7시 금지" → allow 07-22
            outside_m = re.search(r"(그\s*외|밖|나머지\s*시간|이외)[^.]*?(승인|허락|확인)", clause)
            tw["outside"] = "approval" if outside_m else "block"
            patch["time_window"] = tw
            continue
        # ---- what happens outside the time window ("그 외 시간은 승인 받아")
        if re.search(r"(그\s*외|이외|밖|나머지)\s*(시간|때)|시간\s*(외|밖)", clause) and act:
            tw = patch.get("time_window") or {}
            if patch.get("time_window") is None and "time_window" not in patch:
                notes.append(f"'{clause}' — 먼저 허용 시간대를 알려 주세요 (예: 평일 9시부터 18시까지)")
                continue
            tw["outside"] = "approval" if act == "approval" else "block"
            patch["time_window"] = tw
            continue
        # ---- velocity ("1분에 5건")
        mv = re.search(r"(\d+)\s*(초|분)\s*(?:에|당|동안)?\s*(\d+)\s*(?:건|번|회)", clause)
        if mv and not amts:
            patch["velocity_window_sec"] = int(mv.group(1)) * (60 if mv.group(2) == "분" else 1)
            patch["velocity_max_tx"] = int(mv.group(3))
            continue
        # ---- channels
        chans = [k for k, rx in _CHANNEL_WORDS.items() if rx.search(clause)]
        skills = _skill_targets(clause, cat)
        if chans and not skills:
            if _ONLY.search(clause):
                patch.setdefault("channel_rules", {}).update({k: ("allow" if k in chans else "block") for k in CHANNELS})
            else:
                a = act or ("approval" if _APPROVE.search(clause) else None)
                if a:
                    patch.setdefault("channel_rules", {}).update({k: a for k in chans})
                else:
                    notes.append(f"'{clause}' — 결제 경로를 허용·승인·금지 중 어떻게 할지 알 수 없습니다")
            continue
        # ---- skills / categories
        if skills:
            cap = amts[0] if amts and re.search(r"까지|이하|최대|넘지|한도|상한", clause) else None
            if _ONLY.search(clause):
                patch["default_skill_action"] = "block"
                for m_, v in skills:
                    patch.setdefault("skill_rules_set", []).append(
                        {"match": m_, "value": v, "action": "allow", "max_per_tx_usd": cap})
            else:
                a = act or ("allow" if cap else None)
                if a is None:
                    notes.append(f"'{clause}' — 이 스킬을 자동·승인·금지 중 어떻게 할지 알 수 없습니다")
                    continue
                for m_, v in skills:
                    patch.setdefault("skill_rules_set", []).append(
                        {"match": m_, "value": v, "action": a, "max_per_tx_usd": cap})
            if _REST.search(clause):
                rest = re.split(r"나머지|그\s*외|그\s*밖|기타|다른", clause, maxsplit=1)[-1]
                ra = _action(rest)
                if ra:
                    patch["default_skill_action"] = ra
            continue
        if _REST.search(clause) and act:
            patch["default_skill_action"] = act
            continue
        # ---- approval threshold
        if _APPROVE.search(clause) and not _AUTO.search(clause):
            if amts and re.search(r"넘|초과|이상|over|부터|보다\s*크", clause):
                patch["require_approval_over_usd"] = amts[0]
                continue
            if re.search(r"모든|매번|항상|전부|모두|다\s", clause):
                patch["require_approval_over_usd"] = "0"
                continue
        if re.search(r"승인\s*없이|승인\s*안\s*받|자동\s*결제", clause) and not amts:
            patch["require_approval_over_usd"] = None
            continue
        # ---- limits
        if amts:
            if re.search(r"건당|한\s*번에|1회|회당|한\s*건|번에", clause):
                patch["max_per_tx_usd"] = amts[0]
                used = True
                amts = amts[1:] if len(amts) > 1 and re.search(r"하루|일일|매일|한\s*달|월", clause) else amts
            if re.search(r"하루|일일|매일|24\s*시간|날마다|오늘", clause):
                patch["daily_limit_usd"] = amts[-1] if "max_per_tx_usd" in patch and len(amts) > 1 else amts[0]
                used = True
            if re.search(r"한\s*달|월간|매월|월\s*한도|30\s*일|월\s*\d|월에", clause):
                patch["monthly_limit_usd"] = amts[-1]
                used = True
            if not used:
                notes.append(f"'{clause}' — 금액이 건당·일일·월 한도 중 무엇인지 알 수 없습니다")
            continue
        if re.search(r"월\s*한도\s*(없|해제|풀)", clause):
            patch["monthly_limit_usd"] = None
            continue
        if not used:
            notes.append(f"'{clause}' — 이해하지 못해 반영하지 않았습니다")
    if "원" in text and re.search(r"\d\s*원", text):
        notes.append("원화 금액은 지원하지 않습니다. 달러(USD)로 적어 주세요")
    return patch, notes


# ====================================================================== LLM drafting
def _llm_system(base: SpendPolicy, cat: dict[str, Any]) -> str:
    agents = "; ".join(f"{a['id']}({a['name']}, {a['category']})" for a in cat["agents"])
    cats = ", ".join(c["name"] for c in cat["categories"])
    chans = ", ".join(f"{k}={v}" for k, v in CHANNELS.items())
    current = json.dumps({k: v for k, v in base.model_dump().items() if k in (
        "enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd", "allowed_tokens",
        "default_skill_action", "skill_rules", "channel_rules", "time_window", "velocity_max_tx", "velocity_window_sec")},
        ensure_ascii=False)
    return f"""너는 AI 에이전트 지갑의 지출 정책 편집기다. 사용자의 한국어 설명을 정책 패치(JSON)로 바꾼다.
설명에 나온 것만 바꾸고, 언급하지 않은 항목은 패치에 넣지 않는다. 지어내지 않는다.
반드시 JSON 객체 하나만 출력한다: {{"patch": {{...}}, "summary": "바뀌는 내용 한 문장", "questions": ["모호해서 반영하지 못한 점"]}}

패치 키(모두 선택):
- max_per_tx_usd: 건당 최대 결제액, USD 문자열(예 "0.50")
- daily_limit_usd: 최근 24시간 누적 한도
- monthly_limit_usd: 최근 30일 누적 한도. 해제는 null
- require_approval_over_usd: 이 금액을 넘는 결제는 사람 승인. 모든 결제 승인은 "0", 승인 없음은 null
- allowed_tokens: ["USDC"], ["USDT"], ["USDC","USDT"] 중 하나
- default_skill_action: 규칙이 없는 스킬의 동작 "allow"(자동 결제)|"approval"(사람 승인)|"block"(구매 금지)
- skill_rules_set: [{{"match":"category"|"agent", "value":카테고리 이름 또는 에이전트 id, "action":"allow"|"approval"|"block", "max_per_tx_usd":선택}}]
- skill_rules_remove: [{{"match":..., "value":...}}]
- channel_rules: {{경로 id: "allow"|"approval"|"block"}}
- time_window: {{"start_hour":0~23, "end_hour":1~24, "weekdays":[0=월 … 6=일], "outside":"block"|"approval"}}. 해제는 null
- velocity_max_tx, velocity_window_sec: 결제 빈도 제한(예 60초에 5건)
- enabled: false 이면 모든 결제를 막는다

카테고리: {cats}
에이전트: {agents}
결제 경로: {chans}
규칙: "~만 쓰게"는 해당 스킬 allow + default_skill_action "block". "번역"은 translator·translator-lite 에이전트다.
금액은 USD다. 원화가 나오면 금액 항목은 넣지 말고 questions에 적는다.
현재 정책: {current}"""


async def llm_patch(llm: LlmClient, text: str, base: SpendPolicy, cat: dict[str, Any]) -> tuple[dict[str, Any], str, list[str]]:
    out = await llm.complete_json(_llm_system(base, cat), text)
    if not isinstance(out, dict) or not isinstance(out.get("patch"), dict):
        raise DraftError("모델 응답에 patch 가 없습니다")
    questions = [str(q) for q in out.get("questions") or [] if q]
    return out["patch"], str(out.get("summary") or ""), questions


async def draft(text: str, base: SpendPolicy, cat: dict[str, Any], llm: LlmClient | None, *,
                use_llm: bool = True) -> dict[str, Any]:
    """Natural language → validated policy draft (+ diff, summary, notes). Never applies anything."""
    t0 = time.time()
    text = (text or "").strip()
    if not text:
        raise DraftError("정책 설명을 입력해 주세요")
    source, model, explanation = "rules", None, ""
    notes: list[str] = []
    patch: dict[str, Any] | None = None
    policy = base
    if use_llm and llm is not None:
        try:
            if await llm.available():
                mp, explanation, questions = await llm_patch(llm, text, base, cat)
                policy, extra = apply_patch(base, mp, cat)
                patch, source, model, notes = mp, "llm", llm.model, questions + extra
        except DraftError as e:  # the model produced values the policy rejects
            notes = [f"모델 초안을 그대로 쓸 수 없어 규칙 기반으로 해석했습니다 ({e})"]
        except Exception as e:  # noqa: BLE001 - model down / timeout / bad JSON → rule parser
            log.warning("policy draft via LLM failed, using the rule parser: %s", e)
            notes = ["모델을 쓸 수 없어 규칙 기반으로 해석했습니다"]
    if patch is None or not changes(base, policy, cat):
        rp, rnotes = rule_parse(text, cat)
        rpolicy, extra = apply_patch(base, rp, cat)
        if patch is None or changes(base, rpolicy, cat):
            if patch is not None:
                notes.append("모델이 바꿀 항목을 찾지 못해 규칙 기반 해석을 적용했습니다")
            policy, patch, source, model, explanation = rpolicy, rp, "rules", None, ""
            notes += rnotes + extra
    diff = changes(base, policy, cat)
    summary = ("; ".join(f"{c['label']} {c['before']} → {c['after']}" for c in diff) if diff
               else "바뀌는 항목이 없습니다")
    return {"policy": policy.model_dump(), "changes": diff, "summary": summary, "explanation": explanation,
            "notes": list(dict.fromkeys(notes)), "source": source, "model": model, "patch": patch,
            "describe": describe(policy, cat), "elapsed_ms": int((time.time() - t0) * 1000)}


# ====================================================================== simulation
def simulate(policy: SpendPolicy, ctx: GuardContext, cat: dict[str, Any], *, merchant: str, pay_to: str,
             payer: str, channels: list[str] | None = None, token: str = "USDC",
             network: str = "hashkey-testnet") -> dict[str, Any]:
    """Run the real policy engine on representative purchases (catalogue prices × payment channels)."""
    chans = [c for c in (channels or list(CHANNELS)) if c in CHANNELS]
    when = ctx.now
    rows, totals = [], {"allow": 0, "approval_required": 0, "deny": 0}
    for a in cat["agents"]:
        for smp in a["samples"]:
            cells: dict[str, Any] = {}
            for ch in chans:
                intent = PaymentIntent(kind="payment", payer=payer, merchant_name=merchant, pay_to=pay_to,
                                       amount_usd=smp["amount"], token=token, network=network,
                                       cart_expiry=when + timedelta(minutes=30), authorized_at=when,
                                       merchant_signature="valid", totals_consistent=True, agent_id=a["id"],
                                       agent_name=a["name"], category=a["category"], channel=ch)
                d = evaluate(policy, intent, ctx)
                totals[d.result] += 1
                cells[ch] = {"result": d.result, "reasons": [v.detail for v in d.violations][:4],
                             "codes": [v.code for v in d.violations]}
            action, rule = skill_action(policy, a["id"], a["category"])
            rows.append({"agent_id": a["id"], "agent_name": a["name"], "category": a["category"], "icon": a.get("icon"),
                         "label": smp["label"], "amount": smp["amount"], "skill_action": action,
                         "rule": rule.model_dump() if rule else None, "cells": cells})
    local = when.astimezone(timezone(timedelta(hours=policy.time_window.tz_offset_hours if policy.time_window else 9)))
    return {"channels": [{"id": c, "label": CHANNELS[c]} for c in chans], "rows": rows, "totals": totals,
            "context": {"spent_24h_usd": ctx.spent_24h_usd, "spent_30d_usd": ctx.spent_30d_usd,
                        "wallet_frozen": ctx.wallet_frozen, "evaluated_at": local.isoformat(),
                        "weekday": WEEKDAYS_KO[local.weekday()]},
            "describe": describe(policy, cat)}

