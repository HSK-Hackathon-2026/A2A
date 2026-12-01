"""Spend policy studio: natural-language policy drafts, human-readable diffs and policy previews.

A person describes the policy in plain English ("$3 a day, ask me before any image generation, block MCP
payments"). gemma4 turns the text into a *patch* over the current policy (JSON mode); the patch is validated against
``SpendPolicy`` and the live catalogue. Without the model (or when its answer is unusable) a deterministic English
rule parser builds the patch instead.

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

WEEKDAYS = WEEKDAYS_KO  # English day names (the constant keeps its historical name)
ACTIONS = ("allow", "approval", "block")
SCALAR_KEYS = ("enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd",
               "default_skill_action", "velocity_max_tx", "velocity_window_sec")
PATCH_KEYS = set(SCALAR_KEYS) | {"allowed_tokens", "skill_rules_set", "skill_rules_remove", "skill_rules_clear",
                                 "channel_rules", "time_window"}
KNOWN_TOKENS = ("USDC", "USDT")

EXAMPLES = [
    "Spend at most $3 a day and $0.50 per transaction",
    "Ask me before any image generation, pay for translation and search automatically",
    "Block external MCP agents and require approval for the OpenAI API",
    "Only pay on weekdays from 9 to 18 and ask for approval outside those hours",
    "Pay only with USDC and ask me for anything over $0.10",
    "Only allow images and translation, block everything else",
    "Require my approval for A2A requests",
]


class DraftError(ValueError):
    pass


# ====================================================================== catalogue
def catalog(db: Any) -> dict[str, Any]:
    """Active agents with representative prices (fee included) and categories, from the market database."""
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
                samples = [{"label": "Sample input, 1 call", "amount": q["total"]}]
            except Exception:  # noqa: BLE001 - catalogue rows are already validated; keep the page alive
                samples = [{"label": r["label"], "amount": r["total"]} for r in price_list(pricing, a["fee_rate"])][:1]
        agents.append({"id": a["id"], "name": a["name"], "category": a["category"] or "Other",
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
        for a in agents:  # partial name ("image generation" → image-gen)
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
            notes.append(f"Ignored the unknown field '{k}'")
    for k in SCALAR_KEYS:
        if k in patch:
            v = patch[k]
            if k == "default_skill_action" and v not in ACTIONS:
                notes.append(f"Ignored the unsupported default action '{v}'")
                continue
            d[k] = v
    if "allowed_tokens" in patch:
        toks = [str(t).upper().strip() for t in patch["allowed_tokens"] or []]
        toks = [t for t in dict.fromkeys(toks) if t in KNOWN_TOKENS]
        if toks:
            d["allowed_tokens"] = toks
        else:
            notes.append("Payment tokens must be USDC and/or USDT, so the token setting was left unchanged")
    rules = [] if patch.get("skill_rules_clear") else list(d.get("skill_rules") or [])
    for r in patch.get("skill_rules_remove") or []:
        t = _norm_target(str(r.get("match") or "category"), str(r.get("value") or ""), cat)
        if t:
            rules = [x for x in rules if (x["match"], x["value"].lower()) != (t[0], t[1].lower())]
    for r in patch.get("skill_rules_set") or []:
        t = _norm_target(str(r.get("match") or "category"), str(r.get("value") or ""), cat)
        if not t:
            notes.append(f"Ignored the rule for {('agent' if r.get('match') == 'agent' else 'category')} "
                         f"'{r.get('value')}', which is not on the market")
            continue
        action = r.get("action") if r.get("action") in ACTIONS else "allow"
        rules = [x for x in rules if (x["match"], x["value"].lower()) != (t[0], t[1].lower())]
        rules.append({"match": t[0], "value": t[1], "action": action, "max_per_tx_usd": r.get("max_per_tx_usd")})
    d["skill_rules"] = rules
    if "channel_rules" in patch:
        ch = dict(d.get("channel_rules") or {})
        for k, v in (patch["channel_rules"] or {}).items():
            if k not in CHANNELS or v not in ACTIONS:
                notes.append(f"Ignored the payment channel rule '{k}: {v}'")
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
        raise DraftError(f"Invalid policy values — {msgs}") from e


# ====================================================================== human-readable policy
def _money(v: str | None, none: str = "None") -> str:
    return f"${v}" if v not in (None, "") else none


def _agent_name(cat: dict[str, Any] | None, aid: str) -> str:
    for a in (cat or {}).get("agents") or []:
        if a["id"] == aid:
            return a["name"]
    return aid


def rule_text(r: dict[str, Any], cat: dict[str, Any] | None = None) -> str:
    target = _agent_name(cat, r["value"]) if r["match"] == "agent" else f"{r['value']} category"
    cap = f" (up to ${r['max_per_tx_usd']} per transaction)" if r.get("max_per_tx_usd") else ""
    return f"{target}: {ACTION_LABEL.get(r['action'], r['action'])}{cap}"


def window_text(tw: dict[str, Any] | None) -> str:
    if not tw:
        return "No restriction"
    t = TimeWindow(**tw)
    return f"{t.describe()} (outside: {'human approval' if t.outside == 'approval' else 'blocked'})"


def describe(policy: SpendPolicy | dict[str, Any], cat: dict[str, Any] | None = None) -> list[str]:
    """One-liners for the page summary, Delego's prompt and its guard-status answer."""
    p = policy if isinstance(policy, SpendPolicy) else SpendPolicy(**policy)
    out = [f"Limits: ${p.max_per_tx_usd} per transaction · ${p.daily_limit_usd} per day"
           + (f" · ${p.monthly_limit_usd} per month" if p.monthly_limit_usd else "")]
    thr = p.require_approval_over_usd
    out.append("Approval: " + ("none (auto-pay within the limits)" if thr is None else "every payment"
                               if to_decimal(thr) == 0 else f"human approval for payments over ${thr}"))
    rules = [rule_text(r.model_dump(), cat) for r in p.skill_rules]
    out.append(f"Agent scope: default {ACTION_LABEL[p.default_skill_action]}" + (" · " + " · ".join(rules) if rules else ""))
    ch = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in p.channel_rules.items()]
    out.append("Payment channels: " + (" · ".join(ch) if ch else "all channels allowed"))
    out.append("Allowed hours: " + window_text(p.time_window.model_dump() if p.time_window else None))
    out.append("Payment tokens: " + ", ".join(p.allowed_tokens))
    if not p.enabled:
        out.insert(0, "Policy off: every payment is blocked")
    return out


def changes(before: SpendPolicy, after: SpendPolicy, cat: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Field-by-field diff in plain English."""
    out: list[dict[str, str]] = []

    def add(field: str, label: str, a: str, b: str) -> None:
        if a != b:
            out.append({"field": field, "label": label, "before": a, "after": b})

    add("enabled", "Policy", "On" if before.enabled else "Off", "On" if after.enabled else "Off")
    add("max_per_tx_usd", "Per-transaction limit", _money(before.max_per_tx_usd), _money(after.max_per_tx_usd))
    add("daily_limit_usd", "Daily limit", _money(before.daily_limit_usd), _money(after.daily_limit_usd))
    add("monthly_limit_usd", "Monthly limit", _money(before.monthly_limit_usd), _money(after.monthly_limit_usd))

    def thr(p: SpendPolicy) -> str:
        t = p.require_approval_over_usd
        return "None" if t is None else "Every payment" if to_decimal(t) == 0 else f"Over ${t}"

    add("require_approval_over_usd", "Human approval", thr(before), thr(after))
    add("default_skill_action", "Agents without a rule", ACTION_LABEL[before.default_skill_action],
        ACTION_LABEL[after.default_skill_action])
    rb = [rule_text(r.model_dump(), cat) for r in before.skill_rules]
    ra = [rule_text(r.model_dump(), cat) for r in after.skill_rules]
    add("skill_rules", "Agent & category rules", " · ".join(rb) or "None", " · ".join(ra) or "None")
    cb = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in sorted(before.channel_rules.items())]
    ca = [f"{CHANNELS[k]} {ACTION_LABEL[v]}" for k, v in sorted(after.channel_rules.items())]
    add("channel_rules", "Payment channels", " · ".join(cb) or "All allowed", " · ".join(ca) or "All allowed")
    add("time_window", "Allowed hours", window_text(before.time_window.model_dump() if before.time_window else None),
        window_text(after.time_window.model_dump() if after.time_window else None))
    add("allowed_tokens", "Payment tokens", ", ".join(before.allowed_tokens), ", ".join(after.allowed_tokens))
    add("velocity", "Payment rate", f"{before.velocity_max_tx} per {before.velocity_window_sec}s",
        f"{after.velocity_max_tx} per {after.velocity_window_sec}s")
    return out


# ====================================================================== rule-based English parser (fallback)
_AMOUNT = re.compile(r"\$\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(dollars?|bucks?|usd|cents?|¢)(?![a-z])", re.I)
_BLOCK = re.compile(r"\b(?:block(?:ed|s)?|ban(?:ned)?|forbid(?:den)?|disallow(?:ed)?|prohibit(?:ed)?|den(?:y|ied)|"
                    r"never|stop|exclude[ds]?|not allowed|can(?:no|')t|don'?t|do not|must not|mustn'?t)\b|"
                    r"\bno\b(?!\s+(?:approval|more|monthly|daily|limit|need|cap))", re.I)
_APPROVE = re.compile(r"\b(?:approv\w*|ask(?:s|ing)?\s+(?:me|first|for)|check with me|confirm\w*|permission|"
                      r"sign[- ]off|my ok)\b", re.I)
_AUTO = re.compile(r"\b(?:auto(?:matic(?:ally)?)?|freely|without (?:my |human |any )?(?:approval|asking)|"
                   r"no approval|allow(?:ed|s)?|let|can (?:use|pay|buy)|ok to|okay to|go ahead)\b", re.I)
_ONLY = re.compile(r"\b(?:only|exclusively|just)\b", re.I)
_REST = re.compile(r"\b(?:everything else|anything else|the rest|all (?:the )?others?|all other \w+|other agents|"
                   r"other skills|other categories)\b", re.I)
_FILLER = re.compile(r"^(?:please|thanks|thank you|ok|okay|and|also|then)$", re.I)
_VERBS = (r"(?:block|ban|forbid|allow|ask|require|approve|only|pay|spend|use|let|keep|stop|never|don'?t|do not|"
          r"need|limit|cap|deny|prohibit|disallow|pause|resume|turn|set|make|permit|auto\w*|no)")
_SPLIT = re.compile(rf"(?<!\d)\.(?!\d)|[\n;!?]|,(?=\s|$)\s*(?:and\s+|but\s+|then\s+)?|\s+(?:but|then|also)\s+|"
                    rf"\s+and\s+(?={_VERBS}\b)", re.I)
_CHANNEL_WORDS: dict[str, re.Pattern[str]] = {
    "a2a": re.compile(r"\ba2a\b|agent[- ]to[- ]agent", re.I),
    "mcp": re.compile(r"\bmcp\b|\bclaude\b|external agents?(?!\s+(?:via|over|through|using)\s+a2a)", re.I),
    "openai": re.compile(r"openai|\bsdk\b", re.I),
    "chat": re.compile(r"\bdelego chat\b|\bchat\b|\bconversations?\b", re.I),
    "web": re.compile(r"\bweb\b(?!\s+search)|\bbrowser\b|\bconsole\b", re.I),
    "api": re.compile(r"\b(?:http|rest)\s+api\b", re.I),
}
_SYNONYMS: list[tuple[re.Pattern[str], str, list[str]]] = [  # word → (match, values)
    (re.compile(r"\btranslat\w*", re.I), "agent", ["translator", "translator-lite"]),
    (re.compile(r"\bsummar\w*", re.I), "agent", ["summarizer"]),
    (re.compile(r"\bsketch\w*", re.I), "agent", ["sketch-image"]),
    (re.compile(r"\b(?:images?|pictures?|drawings?|draw|photos?|illustrations?|image generation)\b", re.I),
     "category", ["Image"]),
    (re.compile(r"\b(?:search(?:es|ing)?|web search|look[- ]?ups?)\b", re.I), "category", ["Search"]),
    (re.compile(r"\bunit conver\w*", re.I), "agent", ["unit-converter"]),
    (re.compile(r"\bword stat\w*", re.I), "agent", ["word-stats"]),
]
_PER_TX = re.compile(r"\bper[- ](?:transaction|payment|purchase|call|tx)\b|\beach (?:payment|transaction|purchase|call)\b|"
                     r"\ba (?:payment|transaction|purchase|call)\b|\bat a time\b|\bsingle (?:payment|transaction)\b", re.I)
_DAILY = re.compile(r"\b(?:a|per|each) day\b|\bdaily\b|\bper 24 ?h(?:ours)?\b|\b24 hours\b|\btoday\b|\bevery day\b", re.I)
_MONTHLY = re.compile(r"\b(?:a|per|each) month\b|\bmonthly\b|\b30 days\b", re.I)
_HOUR = r"(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?"
_RANGE = re.compile(rf"{_HOUR}\s*(?:to|-|–|until|till|and)\s*{_HOUR}", re.I)
_TIME_CONTEXT = re.compile(r"\b(?:am|pm|a\.m\.|p\.m\.|o'?clock|hours?|between|from|until|till|night|morning|evening)\b"
                           r"|\d:\d\d", re.I)


def _amounts(text: str) -> list[str]:
    return [a for _, _, a in _amount_spans(text)]


def _amount_spans(text: str) -> list[tuple[int, int, str]]:
    out = []
    for m in _AMOUNT.finditer(text):
        if m.group(1):
            out.append((m.start(), m.end(), fmt_amount(to_decimal(m.group(1)))))
        else:
            v = to_decimal(m.group(2))
            if m.group(3).lower().startswith(("cent", "¢")):
                v = v / 100
            out.append((m.start(), m.end(), fmt_amount(v)))
    return out


def _skill_targets(clause: str, cat: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def add(t: tuple[str, str] | None) -> None:
        if not t or t in found:
            return
        if t[0] == "category" and any(f[0] == "agent" and _cat_of(cat, f[1]) == t[1] for f in found):
            return  # "sketch image is blocked" names one image agent, not the whole image category
        found.append(t)

    low = clause.lower()
    for a in cat["agents"]:
        name = a["name"].lower().split(" (")[0]
        if a["id"].lower() in low or (len(name) >= 4 and name in low):
            add(("agent", a["id"]))
    for rx, match, values in _SYNONYMS:
        if rx.search(clause):
            for v in values:
                add(_norm_target(match, v, cat))
    for c in cat["categories"]:
        if re.search(rf"\b{re.escape(c['name'])}\b", clause, re.I):
            add(("category", c["name"]))
    return found


def _cat_of(cat: dict[str, Any], aid: str) -> str | None:
    return next((a["category"] for a in cat["agents"] if a["id"] == aid), None)


def _hours(clause: str) -> tuple[int, int] | None:
    def h(word: str, ampm: str | None) -> int:
        v = int(word)
        mark = (ampm or "").lower().replace(".", "")
        if mark == "pm" and v < 12:
            v += 12
        if mark == "am" and v == 12:
            v = 0
        return v

    if re.search(r"\b(?:business|working|office) hours\b", clause, re.I):
        return 9, 18
    if not _TIME_CONTEXT.search(clause):
        return None
    m = _RANGE.search(clause)
    if not m:
        return None
    start_mark = m.group(3)
    end_mark = m.group(6)
    start = h(m.group(1), start_mark or (end_mark if end_mark and int(m.group(1)) <= int(m.group(4)) else None))
    end = h(m.group(4), end_mark)
    if not (0 <= start <= 24 and 0 <= end <= 24):
        return None
    return start % 24, end or 24


def _weekdays(clause: str) -> list[int] | None:
    low = clause.lower()
    if re.search(r"\bweekdays?\b|\bmonday\s*(?:to|-|–|through)\s*friday\b|\bmon\s*(?:to|-|–)\s*fri\b|"
                 r"\b(?:business|working) days\b", low):
        return [0, 1, 2, 3, 4]
    if re.search(r"\bweekends?\b", low):
        return [5, 6]
    if re.search(r"\bevery day\b|\bany day\b", low):
        return [0, 1, 2, 3, 4, 5, 6]
    return None


def _action(clause: str) -> str | None:
    if _BLOCK.search(clause):
        return "block"
    if _APPROVE.search(clause) and not re.search(r"\bwithout (?:my |human |any )?approval\b|\bno approval\b", clause, re.I):
        return "approval"
    if _AUTO.search(clause):
        return "allow"
    return None


def _limits(clause: str) -> tuple[dict[str, str], list[str]]:
    """Amounts → limits: each amount takes the closest period keyword after it ("$3 a day and $0.50 per
    transaction"), else the closest one before it ("daily limit $3")."""
    kinds = [(m.start(), m.end(), "max_per_tx_usd") for m in _PER_TX.finditer(clause)]
    kinds += [(m.start(), m.end(), "daily_limit_usd") for m in _DAILY.finditer(clause)]
    kinds += [(m.start(), m.end(), "monthly_limit_usd") for m in _MONTHLY.finditer(clause)]
    out: dict[str, str] = {}
    left: list[str] = []
    spans = _amount_spans(clause)
    for i, (start, end, amount) in enumerate(spans):
        nxt = spans[i + 1][0] if i + 1 < len(spans) else len(clause)
        after = [k for k in kinds if end <= k[0] < nxt and k[0] - end <= 30 and k[2] not in out]
        before = [k for k in kinds if k[1] <= start and start - k[1] <= 30 and k[2] not in out]
        pick = min(after, key=lambda k: k[0] - end) if after else max(before, key=lambda k: k[1]) if before else None
        if pick is None:
            left.append(amount)
        else:
            out[pick[2]] = amount
    return out, left


def rule_parse(text: str, cat: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Deterministic English parser for the common policy sentences (used without the model)."""
    patch: dict[str, Any] = {}
    notes: list[str] = []
    clauses = [c.strip(" ,") for c in _SPLIT.split(text.replace("\u00a0", " ")) if c and c.strip(" ,")]
    for clause in clauses:
        if len(clause) <= 2 or _FILLER.match(clause):
            continue
        used = False
        amts = _amounts(clause)
        act = _action(clause)
        low = clause.lower()
        # ---- tokens
        toks = [t for t in KNOWN_TOKENS if re.search(rf"\b{t}\b", clause, re.I)]
        if toks and (_ONLY.search(clause) or len(toks) == 2):
            patch["allowed_tokens"] = toks
            used = True
            if not amts and not _APPROVE.search(clause):
                continue
        # ---- kill switch
        if re.search(r"\b(?:stop|pause|halt|disable|turn off|block)\s+(?:all|every|any)\s+(?:payments?|spending)\b|"
                     r"\bturn off the policy\b|\bdisable the policy\b", clause, re.I):
            patch["enabled"] = False
            notes.append("To stop every payment the policy is turned off. In an emergency the Spend Guard kill switch "
                         "(wallet freeze) is faster")
            continue
        if re.search(r"\b(?:resume|re-?enable|restart)\s+(?:all\s+)?payments\b|\b(?:turn on|enable) the policy\b",
                     clause, re.I):
            patch["enabled"] = True
            continue
        # ---- time window
        hrs, days = _hours(clause), _weekdays(clause)
        if hrs or (days and re.search(r"\b(?:pay\w*|spend\w*|use|purchases?|only)\b", clause, re.I)):
            start, end = hrs or (0, 24)
            if days and not hrs and act == "block" and not _ONLY.search(clause):
                days = [d for d in range(7) if d not in days]  # "no payments on weekends" → allow Mon–Fri
            tw: dict[str, Any] = {"start_hour": start, "end_hour": end, "weekdays": days or [0, 1, 2, 3, 4, 5, 6]}
            if hrs and act == "block" and not _ONLY.search(clause) and "until" not in low:
                tw["start_hour"], tw["end_hour"] = end % 24, start or 24  # "no payments from 10pm to 7am" → 07–22
            outside = re.search(r"\b(?:outside|otherwise|other times|other hours|after hours)\b.*\b(?:approv\w*|ask)\b",
                                clause, re.I)
            tw["outside"] = "approval" if outside else "block"
            patch["time_window"] = tw
            continue
        # ---- what happens outside the time window ("ask for approval outside those hours")
        if re.search(r"\b(?:outside|otherwise|other times|other hours|after hours)\b", clause, re.I) and act:
            if "time_window" not in patch or patch.get("time_window") is None:
                notes.append(f"'{clause}' — first tell me the allowed hours (e.g. weekdays from 9 to 18)")
                continue
            tw = patch["time_window"]
            tw["outside"] = "approval" if act == "approval" else "block"
            continue
        # ---- velocity ("at most 5 payments per minute")
        mv = re.search(r"(\d+)\s*(?:payments?|transactions?|calls?|purchases?|times|tx)\s*(?:per|a|an|every|each|in)\s*"
                       r"(?:(\d+)\s*)?(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", clause, re.I)
        if mv and not amts:
            unit = mv.group(3).lower()
            size = 3600 if unit.startswith(("hour", "hr")) else 60 if unit.startswith("min") else 1
            patch["velocity_window_sec"] = int(mv.group(2) or 1) * size
            patch["velocity_max_tx"] = int(mv.group(1))
            continue
        # ---- channels
        chans = [k for k, rx in _CHANNEL_WORDS.items() if rx.search(clause)]
        skills = _skill_targets(clause, cat)
        if chans and not skills:
            if _ONLY.search(clause) and act != "block":
                patch.setdefault("channel_rules", {}).update({k: ("allow" if k in chans else "block") for k in CHANNELS})
            elif act:
                patch.setdefault("channel_rules", {}).update({k: act for k in chans})
            else:
                notes.append(f"'{clause}' — not sure whether to allow, require approval for or block this payment channel")
            continue
        # ---- agents / categories
        if skills:
            cap = amts[0] if amts and re.search(r"\b(?:up to|at most|max(?:imum)?|no more than|under|below|"
                                                r"cap(?:ped)?|limit(?:ed)?)\b", clause, re.I) else None
            if _ONLY.search(clause) and act != "block":
                patch["default_skill_action"] = "block"
                for m_, v in skills:
                    patch.setdefault("skill_rules_set", []).append(
                        {"match": m_, "value": v, "action": "allow", "max_per_tx_usd": cap})
            else:
                a = act or ("allow" if cap else None)
                if a is None:
                    notes.append(f"'{clause}' — not sure whether to auto-pay, require approval for or block this")
                    continue
                for m_, v in skills:
                    patch.setdefault("skill_rules_set", []).append(
                        {"match": m_, "value": v, "action": a, "max_per_tx_usd": cap})
            rest = _REST.search(clause)
            if rest:
                ra = _action(clause[rest.start():]) or _action(clause[:rest.start()].split()[-1] if clause[:rest.start()].split() else "")
                if ra:
                    patch["default_skill_action"] = ra
            continue
        if _REST.search(clause) and act:
            patch["default_skill_action"] = act
            continue
        # ---- approval threshold
        if _APPROVE.search(clause) and not re.search(r"\bwithout (?:my |human |any )?approval\b|\bno approval\b",
                                                     clause, re.I):
            if amts and re.search(r"\b(?:over|above|more than|exceed\w*|greater than|beyond|bigger than|higher than)\b|>",
                                  clause, re.I):
                patch["require_approval_over_usd"] = amts[0]
                continue
            if re.search(r"\b(?:every|each|all|always|any)\b", clause, re.I):
                patch["require_approval_over_usd"] = "0"
                continue
        if re.search(r"\bwithout (?:my |human |any )?approval\b|\bno approval\b|\bpay automatically\b|\bauto-?pay\b",
                     clause, re.I) and not amts:
            patch["require_approval_over_usd"] = None
            continue
        # ---- limits
        if re.search(r"\b(?:no|remove(?: the)?|drop(?: the)?|without(?: a)?)\s+monthly (?:limit|cap)\b", clause, re.I):
            patch["monthly_limit_usd"] = None
            continue
        if amts:
            found, left = _limits(clause)
            patch.update(found)
            used = used or bool(found)
            if left or not found:
                notes.append(f"'{clause}' — not sure whether the amount is a per-transaction, daily or monthly limit")
            continue
        if not used:
            notes.append(f"'{clause}' — not understood, so nothing was changed")
    if re.search(r"\d\s*(?:won|krw)\b|₩|\b(?:won|krw)\s*\d", text, re.I):
        notes.append("Amounts in Korean won (KRW) are not supported — write them in US dollars (USD)")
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
    return f"""You edit the spend policy of an AI agent's wallet. Turn the user's description into a policy patch (JSON).
Change only what the description mentions; leave every other field out of the patch. Never invent values.
Output exactly one JSON object: {{"patch": {{...}}, "summary": "one English sentence describing the change", "questions": ["anything too ambiguous to apply, in English"]}}

Patch keys (all optional):
- max_per_tx_usd: maximum per payment, USD string (e.g. "0.50")
- daily_limit_usd: limit over the last 24 hours
- monthly_limit_usd: limit over the last 30 days; null removes it
- require_approval_over_usd: payments above this amount need human approval; "0" = every payment, null = no approval
- allowed_tokens: one of ["USDC"], ["USDT"], ["USDC","USDT"]
- default_skill_action: what happens to agents without a rule: "allow" (auto-pay) | "approval" (human approval) | "block" (never buy)
- skill_rules_set: [{{"match":"category"|"agent", "value": category name or agent id, "action":"allow"|"approval"|"block", "max_per_tx_usd": optional}}]
- skill_rules_remove: [{{"match":..., "value":...}}]
- channel_rules: {{channel id: "allow"|"approval"|"block"}}
- time_window: {{"start_hour":0-23, "end_hour":1-24, "weekdays":[0=Mon … 6=Sun], "outside":"block"|"approval"}}; null removes it
- velocity_max_tx, velocity_window_sec: payment rate limit (e.g. 5 payments per 60 seconds)
- enabled: false blocks every payment

Categories: {cats}
Agents: {agents}
Payment channels: {chans}
Rules: "only use X" means allow X and default_skill_action "block". "translation" means the translator and translator-lite agents.
Amounts are in USD. If the user writes another currency, leave amounts out and add a question.
Current policy: {current}"""


async def llm_patch(llm: LlmClient, text: str, base: SpendPolicy, cat: dict[str, Any]) -> tuple[dict[str, Any], str, list[str]]:
    out = await llm.complete_json(_llm_system(base, cat), text)
    if not isinstance(out, dict) or not isinstance(out.get("patch"), dict):
        raise DraftError("The model response has no patch")
    questions = [str(q) for q in out.get("questions") or [] if q]
    return out["patch"], str(out.get("summary") or ""), questions


async def draft(text: str, base: SpendPolicy, cat: dict[str, Any], llm: LlmClient | None, *,
                use_llm: bool = True) -> dict[str, Any]:
    """Natural language → validated policy draft (+ diff, summary, notes). Never applies anything."""
    t0 = time.time()
    text = (text or "").strip()
    if not text:
        raise DraftError("Describe the policy first")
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
            notes = [f"The model's draft could not be used as is, so the rule parser read it instead ({e})"]
        except Exception as e:  # noqa: BLE001 - model down / timeout / bad JSON → rule parser
            log.warning("policy draft via LLM failed, using the rule parser: %s", e)
            notes = ["The model is unavailable, so the rule parser read it instead"]
    if patch is None or not changes(base, policy, cat):
        rp, rnotes = rule_parse(text, cat)
        rpolicy, extra = apply_patch(base, rp, cat)
        if patch is None or changes(base, rpolicy, cat):
            if patch is not None:
                notes.append("The model found nothing to change, so the rule parser's reading was applied")
            policy, patch, source, model, explanation = rpolicy, rp, "rules", None, ""
            notes += rnotes + extra
    diff = changes(base, policy, cat)
    summary = ("; ".join(f"{c['label']} {c['before']} → {c['after']}" for c in diff) if diff
               else "Nothing changes")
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
                        "weekday": WEEKDAYS[local.weekday()]},
            "describe": describe(policy, cat)}
