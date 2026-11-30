"""gemma4 user agent — the LLM speaks the OpenAI-compatible Chat Completions API, skills are bought over MCP.

Per turn the agent
1. opens an MCP session to the market (Streamable HTTP ``/mcp``) advertising the MandatePay client extension,
2. lists the priced ``skill_*`` tools (price lists in ``_meta``) and exposes them to gemma4 as OpenAI functions,
3. for every tool call the MCP server answers ``payment-required``; the extension asks the user's wallet behind
   the built-in Spend Guard (session budget scope) to pay, then retries the call with ``_meta`` payment,
4. answers with results only from tool outputs; the spend footer is computed from real HSP receipts.

The Spend Guard is part of this agent but outside the model's control: the model gets one read-only tool
(``spend_guard_status``); policy changes, the wallet freeze and approvals are human-only actions in the UI.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from typing import Any

import mcp_types as mt
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.guard_client import GuardError
from hspkit.llm import LlmClient, LlmUnavailable, tool_message, tool_spec
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer, MandatePayClient
from hspkit.runtime import HspRuntime
from hspkit.util import new_id
from mcp import Client

from .mcp_bridge import SKILL_PREFIX, tool_name
from .policy_nl import describe as describe_policy

log = logging.getLogger("agent_market.agent")

MAX_STEPS = 7
MAX_PAID_CALLS = 4

SYSTEM = """당신은 사용자의 개인 AI 에이전트입니다. 직접 할 수 없는 작업(최신 정보 검색, 번역, 이미지 생성, 긴 문서 요약 등)은 Agent Market 의 유료 스킬을 MCP 도구(skill_*)로 호출해 처리합니다. 스킬을 호출할 때마다 MandatePay 표준으로 결제됩니다(Cart Mandate → 지출 정책 가드 → 지갑 서명 → HSP 온체인 정산).
규칙:
1. 번역·이미지 생성·웹 검색·문서 요약 요청은 직접 처리하지 말고 반드시 해당 skill_* 도구를 호출합니다. 인사·일반 대화·간단한 계산만 직접 답합니다.
2. 도구 설명의 가격표를 보고 가장 저렴하면서 충분한 스킬과 옵션을 고릅니다(예: 번역은 더 싼 번역 스킬이 있으면 그것을 씁니다).
3. 도구 입력은 도구의 입력 스키마를 정확히 따릅니다.
4. 사용자가 명시한 옵션(등급·품질 등)은 그대로 시도합니다. 결제 허용 여부는 스스로 판단하지 말고 지출 정책 가드에 맡깁니다(가드가 서명 전에 한도·예산·수신자·만료를 검사). 차단되면 차단 사유를 사용자에게 설명하고 더 싼 대안을 제안하되, 사용자가 원하기 전에는 재시도하지 않습니다.
5. 결과는 도구가 돌려준 값만 사용합니다. 이미지는 도구 결과의 image_url 그대로 ![설명](image_url) 로 보여주고, URL·번역문·검색 결과·결제 금액을 절대 지어내지 않습니다. 검색 결과에는 출처 링크를 붙입니다.
6. 한국어로 간결하게 답합니다. 결제 내역·합계 줄은 시스템이 실제 영수증으로 자동 추가하므로 직접 쓰지 않습니다.
7. 지출 정책 가드는 이 에이전트에 내장되어 있습니다. 한도·세션 예산·오늘 지출·승인 대기·최근 차단 사유를 물으면 spend_guard_status 도구(무료, 읽기 전용)로 확인해 답합니다. 정책 변경·지갑 동결·결제 승인은 사람만 '지출 정책'·'지출 가드' 화면에서 할 수 있으므로, 요청받으면 그 화면에서 직접 하도록 안내합니다.
8. 사용자가 정한 지출 범위(스킬·카테고리 규칙)와 방식(결제 경로·시간대)을 지킵니다. 구매 금지인 스킬은 호출하지 말고 허용된 대안을 쓰거나, 대안이 없으면 '지출 정책' 화면에서 바꿀 수 있다고 안내합니다. 승인이 필요한 스킬은 호출하면 사람 승인을 기다린다는 점을 미리 알립니다.

세션 예산: ${budget} (남은 예산 ${remaining}). 지갑 정책: 건당 최대 ${max_tx}, 승인 필요 금액 ${approval}.
사용자가 정한 지출 범위·방식: {scope}"""

GUARD_TOOL = tool_spec("spend_guard_status",
                       "내장 지출 정책 가드 상태를 확인한다 (무료, 읽기 전용): 지갑 잔액·동결 여부, 정책(건당·일일 한도, 승인 기준, "
                       "허용 가맹점), 이번 대화의 세션 예산, 24시간 지출, 승인 대기 결제, 이번 대화의 최근 가드 결정과 차단 사유.",
                       {}, [])
GUARD_TOOL_NAMES = {"spend_guard_status", "wallet_status"}
_GUARD_Q = re.compile(r"한도|예산|지출|가드|승인\s*(대기|기준)|정책|잔액|얼마.{0,6}(썼|남|사용)|동결")
_SKILL_Q = re.compile(r"번역|translate|그려|그림|이미지|image|draw|요약|summar|검색|search|찾아")


def openai_tool(t: mt.Tool) -> dict[str, Any]:
    """MCP tool → OpenAI function definition (price list stays in the description for the model)."""
    params = t.input_schema or {"type": "object", "properties": {}}
    return {"type": "function", "function": {"name": t.name, "description": (t.description or t.title or t.name)[:1024],
                                             "parameters": params}}


class UserAgent:
    def __init__(self, llm: LlmClient, rt: HspRuntime, mcp_url: str):
        self.llm = llm
        self.rt = rt
        self.mcp_url = mcp_url

    async def wallet_snapshot(self, user: dict[str, Any], scope_id: str | None) -> dict[str, Any]:
        assert self.rt.guard
        budget: dict[str, Any] = {}
        wallet: dict[str, Any] = {}
        if scope_id:
            try:
                budget = await self.rt.guard.get_budget(scope_id)
            except GuardError:
                budget = {}
        try:
            wallet = await self.rt.guard.get_wallet(user["wallet_id"])
        except GuardError:
            wallet = {}
        return {"budget": budget, "wallet": wallet}

    async def guard_status(self, user: dict[str, Any], scope_id: str | None) -> dict[str, Any]:
        """Read-only view of the built-in Spend Guard for the model (and the rule-based fallback)."""
        g = self.rt.guard
        snap = await self.wallet_snapshot(user, scope_id)
        w, b = snap.get("wallet") or {}, snap.get("budget") or {}
        pol = w.get("policy") or {}
        try:
            recent = await g.list_decisions(wallet_id=user["wallet_id"], scope_id=scope_id, limit=5)
        except GuardError:
            recent = []
        try:
            pending = await g._req("GET", "/v1/approvals",  # noqa: SLF001 - guard protocol, read only
                                   params={"status": "pending", "wallet_id": user["wallet_id"]})
        except GuardError:
            pending = []
        return {
            "guard": "내장 지출 정책 가드 — 서명 직전에 정책을 검사",
            "wallet": {"frozen": bool(w.get("frozen")), "spent_24h_usd": w.get("spent_24h_usd"),
                       "balances": [{"coin": x.get("coin"), "balance": x.get("balance")} for x in w.get("balances") or []]},
            "policy": {k: pol.get(k) for k in ("enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd",
                                               "require_approval_over_usd", "allowed_merchants", "allowed_tokens",
                                               "default_skill_action", "skill_rules", "channel_rules", "time_window")},
            "policy_summary": policy_lines(pol),
            "session_budget": {k: b.get(k) for k in ("limit_usd", "spent_usd", "remaining_usd")} if b else None,
            "pending_approvals": [{"amount_usd": a["decision"].get("amount_usd"), "summary": a["decision"].get("summary")}
                                  for a in pending[:5]],
            "recent_decisions": [{"result": d.get("result"), "execution": d.get("execution_status"),
                                  "amount_usd": d.get("amount_usd"), "summary": d.get("summary")} for d in recent],
            "human_only": "정책 변경·지갑 동결·결제 승인은 사람만 '지출 가드' 화면에서 할 수 있습니다",
        }

    async def run(self, *, user: dict[str, Any], scope_id: str | None, history: list[dict[str, Any]], text: str,
                  emit: Any, approval_wait: float = 180) -> dict[str, Any]:
        calls: list[dict[str, Any]] = []
        cur: dict[str, Any] = {"call_id": None, "steps": []}

        def on_payment(ev: dict[str, Any]) -> None:
            cur["steps"].append(ev)
            emit({"type": "payment", "call_id": cur["call_id"], **ev})

        def on_message(m: dict[str, Any]) -> None:
            emit({"type": "mcp", "call_id": cur["call_id"], **m})

        def on_approval(d: dict[str, Any]) -> None:
            emit({"type": "approval_required", "call_id": cur["call_id"], "approval_id": d.get("approval_id"),
                  "decision_id": d.get("decision_id"), "amount_usd": d.get("amount_usd"), "summary": d.get("summary"),
                  "wait_sec": int(approval_wait)})

        assert self.rt.guard
        payer = GuardPayer(self.rt.guard, user["wallet_id"], scope_id=scope_id, agent=f"chat:{user['username']}",
                           purpose="agent-call", approval_wait_sec=approval_wait, on_approval=on_approval)
        ext = MandatePayClient(payer, on_event=on_payment, on_message=on_message)
        emit({"type": "status", "text": "MCP 서버에 연결하는 중…"})
        async with Client(self.mcp_url, extensions=[ext], read_timeout_seconds=600) as mcp:
            caps = getattr(mcp, "server_capabilities", None)
            emit({"type": "mcp", "direction": "in", "method": "initialize",
                  "summary": f"← initialize · extensions {list(((caps.extensions if caps else None) or {}).keys())}",
                  "payload": {"extensions": (caps.extensions if caps else None) or {}}})
            listed = await mcp.list_tools()
            skills = [t for t in listed.tools if t.name.startswith(SKILL_PREFIX)]
            emit({"type": "mcp", "direction": "in", "method": "tools/list", "summary": f"← tools/list · 유료 스킬 {len(skills)}개",
                  "payload": [{"name": t.name, "price": ((t.meta or {}).get(mp.META_PRICING) or {}).get("priceList")}
                              for t in skills]})
            ctx = {"mcp": mcp, "user": user, "scope_id": scope_id, "skills": {t.name: t for t in skills}, "calls": calls,
                   "cur": cur, "emit": emit}
            if await self.llm.available():
                try:
                    return await self._llm_loop(ctx, history, text)
                except LlmUnavailable as e:
                    emit({"type": "error", "text": f"LLM 호출 실패 → 규칙 기반 폴백으로 전환: {e}"})
            return await self._fallback(ctx, text)

    # ------------------------------------------------------------------ one paid MCP call
    async def _call_skill(self, ctx: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
        emit = ctx["emit"]
        t: mt.Tool | None = ctx["skills"].get(name)
        meta = (t.meta or {}) if t else {}
        price = meta.get(mp.META_PRICING) or {}
        skill = meta.get(mp.IDENTIFIER + "/skill") or {}
        call_id = new_id("c")
        ctx["cur"].update({"call_id": call_id, "steps": []})
        price_view = {"from": price.get("fromUsd"), "to": price.get("toUsd"), "list": price.get("priceList")}
        emit({"type": "tool_call", "call_id": call_id, "tool": name, "agent_id": skill.get("agentId"),
              "title": t.title if t else name, "arguments": args, "price": price_view})
        emit({"type": "mcp", "call_id": call_id, "direction": "out", "method": "tools/call",
              "summary": f"→ tools/call {name} (결제 정보 없음)", "payload": {"name": name, "arguments": args}})
        try:
            r = await ctx["mcp"].call_tool(name, args)
        except Exception as e:  # noqa: BLE001 - surface to the model and the UI
            log.exception("mcp call failed")
            rec = {"call_id": call_id, "tool": name, "agent_id": skill.get("agentId"), "title": t.title if t else name,
                   "status": "error", "error": str(e), "steps": list(ctx["cur"]["steps"]), "arguments": args,
                   "price": price_view}
            ctx["calls"].append(rec)
            emit({"type": "tool_result", **rec})
            return rec
        rec = record_from_result(call_id, name, t, r)
        rec.update({"steps": list(ctx["cur"]["steps"]), "arguments": args, "price": price_view})
        ctx["calls"].append(rec)
        emit({"type": "tool_result", **rec})
        return rec

    # ------------------------------------------------------------------ LLM loop (OpenAI-compatible API)
    async def _llm_loop(self, ctx: dict[str, Any], history: list[dict[str, Any]], text: str) -> dict[str, Any]:
        emit = ctx["emit"]
        snap = await self.wallet_snapshot(ctx["user"], ctx["scope_id"])
        pol = (snap.get("wallet") or {}).get("policy") or {}
        b = snap.get("budget") or {}
        system = SYSTEM.format(budget=b.get("limit_usd", "-"), remaining=b.get("remaining_usd", "-"),
                               max_tx=pol.get("max_per_tx_usd", "?"), approval=pol.get("require_approval_over_usd") or "없음",
                               scope=policy_scope_text(pol))
        tools = [openai_tool(t) for t in ctx["skills"].values()] + [GUARD_TOOL]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages += [{"role": m["role"], "content": strip_spend_footer(m.get("content") or "")} for m in history[-8:]
                     if m.get("role") in ("user", "assistant")]
        messages.append({"role": "user", "content": text})
        paid = 0
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        for step in range(MAX_STEPS):
            emit({"type": "status", "text": "생각하는 중…" if step == 0 else "결과를 검토하는 중…"})
            res = await self.llm.chat(messages, tools=tools, temperature=0.2)
            usage["prompt_tokens"] += res.prompt_tokens
            usage["completion_tokens"] += res.eval_tokens
            emit({"type": "llm", "step": step + 1, "model": self.llm.model, "elapsed": round(res.elapsed, 2),
                  "tool_calls": [{"name": c.name, "arguments": c.arguments} for c in res.tool_calls],
                  "api": self.llm.info().get("api")})
            if not res.tool_calls:
                answer = sanitize_answer(res.content.strip() or "(응답 없음)", ctx["calls"])
                return self._finish(ctx, answer, self.llm.model, usage)
            messages.append(res.raw.get("message") or {"role": "assistant", "content": res.content})
            for tc in res.tool_calls:
                if tc.name in GUARD_TOOL_NAMES:
                    payload: Any = await self.guard_status(ctx["user"], ctx["scope_id"])
                    emit({"type": "status", "text": "지출 가드 상태를 확인하는 중…"})
                elif tc.name in ctx["skills"]:
                    if paid >= MAX_PAID_CALLS:
                        payload = {"status": "refused", "error": f"한 번의 요청에서 유료 호출은 최대 {MAX_PAID_CALLS}회입니다"}
                    else:
                        paid += 1
                        args = tc.arguments if isinstance(tc.arguments, dict) else {}
                        args.pop("_raw", None)
                        rec = await self._call_skill(ctx, tc.name, args)
                        payload = llm_payload(rec)
                else:
                    payload = {"status": "error", "error": f"unknown tool {tc.name}"}
                messages.append(tool_message(tc.name, _shrink(payload), tc.id))
        return self._finish(ctx, "작업 단계가 너무 많아 중단했습니다. 요청을 나눠서 다시 시도해 주세요.", self.llm.model, usage)

    # ------------------------------------------------------------------ deterministic fallback
    async def _fallback(self, ctx: dict[str, Any], text: str) -> dict[str, Any]:
        if is_guard_question(text):
            status = await self.guard_status(ctx["user"], ctx["scope_id"])
            return self._finish(ctx, compose_guard_answer(status), "rule-based-fallback", None)
        plan = route_intent(text)
        if plan is None:
            return self._finish(ctx, "안녕하세요! 검색·번역·이미지 생성·요약이 필요하면 말씀해 주세요. 필요한 스킬을 마켓에서 "
                                     "MCP 로 구매해 처리합니다. (LLM 미연결: 규칙 기반 모드)", "rule-based-fallback", None)
        agent_id, input_ = plan
        name = tool_name(agent_id)
        if name not in ctx["skills"]:
            return self._finish(ctx, f"스킬 `{agent_id}` 을(를) 찾을 수 없습니다.", "rule-based-fallback", None)
        rec = await self._call_skill(ctx, name, input_)
        return self._finish(ctx, compose_fallback_answer(agent_id, rec), "rule-based-fallback", None)

    def _finish(self, ctx: dict[str, Any], answer: str, mode: str, usage: dict[str, int] | None) -> dict[str, Any]:
        receipts = [c["receipt"] for c in ctx["calls"] if c.get("receipt")]
        return {"answer": answer, "mode": mode, "calls": ctx["calls"], "receipts": receipts,
                "total_usd": mp.total_usd(receipts), "usage": usage}


# ====================================================================== helpers
def record_from_result(call_id: str, name: str, t: mt.Tool | None, r: Any) -> dict[str, Any]:
    meta = getattr(r, "meta", None) or {}
    sc = getattr(r, "structured_content", None) or {}
    text = "\n".join(c.text for c in (getattr(r, "content", None) or []) if getattr(c, "type", "") == "text")
    skill = ((t.meta or {}) if t else {}).get(mp.IDENTIFIER + "/skill") or {}
    st = meta.get(mp.META_STATUS) or {}
    rec: dict[str, Any] = {
        "call_id": call_id, "tool": name, "agent_id": skill.get("agentId") or name[len(SKILL_PREFIX):].replace("_", "-"),
        "title": t.title if t else name, "receipt": meta.get(mp.META_RECEIPT), "settlement": meta.get(mp.X402_META_RESPONSE),
        "decision": meta.get(mp.META_DECISION) or sc.get("decision"), "refund": meta.get(mp.META_REFUND) or sc.get("refund"),
        "mode": st.get("mode") or "native",
    }
    if not getattr(r, "is_error", False):
        rec.update({"status": "succeeded", "result": sc.get("result"), "text": text[:4000],
                    "invocation_id": sc.get("invocationId"), "duration_ms": sc.get("durationMs")})
    else:
        rec.update({"status": str(sc.get("error") or st.get("code") or "error"), "error": sc.get("message") or text[:600]})
        if st.get("approvalId"):
            rec["approval_id"] = st.get("approvalId")
    return rec


def llm_payload(rec: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"status": rec.get("status")}
    if rec.get("status") == "succeeded":
        out["result"] = rec.get("result") if rec.get("result") is not None else rec.get("text")
        out["paid_usd"] = (rec.get("receipt") or {}).get("amountUsd")
    else:
        out["error"] = rec.get("error")
        d = rec.get("decision") or {}
        if d.get("violations"):
            out["violations"] = [f"{v.get('code')}: {v.get('detail')}" for v in d["violations"]]
        if rec.get("refund"):
            out["refund"] = rec["refund"]
    return out


_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_SPEND_LINE_RE = re.compile(r"^\s*(?:[—–-]+\s*)?(?:\**\s*)?(?:사용한 스킬|결제 합계|총 결제|지출 합계|이번 답변에서 결제한 스킬 없음)[^\n]*$",
                            re.M)


def strip_spend_footer(text: str) -> str:
    """Remove system-written spend footers (they are re-computed from receipts; the model must not copy them)."""
    return _SPEND_LINE_RE.sub("", text or "").rstrip()


def sanitize_answer(content: str, calls: list[dict[str, Any]]) -> str:
    """Never let the model claim payments or media that did not happen.

    * markdown images must point at media actually returned by a successful paid call
    * spend lines written by the model are replaced by one computed from real HSP receipts
    """
    media = set()
    for c in calls:
        r = c.get("result") if isinstance(c.get("result"), dict) else {}
        if c.get("status") == "succeeded":
            for k in ("image_url", "png_url"):
                if r.get(k):
                    media.add(r[k])

    def _img(m: re.Match) -> str:
        return m.group(0) if m.group(2) in media else f"*(이미지 없음 — {m.group(1) or '생성되지 않음'})*"

    out = strip_spend_footer(_IMG_RE.sub(_img, content))
    paid = [c for c in calls if (c.get("receipt") or {}).get("amountUsd") and c.get("status") in ("succeeded", mp.Codes.EXECUTION_FAILED)]
    if paid:
        total = sum((to_decimal(c["receipt"]["amountUsd"]) for c in paid), start=Decimal(0))
        names = ", ".join(dict.fromkeys(c.get("title") or c.get("tool") or "?" for c in paid))
        out += f"\n\n— 사용한 스킬: {names} / 결제 합계 ${fmt_amount(total)} (HSP 영수증 기준)"
    else:
        out += "\n\n— 이번 답변에서 결제한 스킬 없음"
    return out


def _shrink(payload: Any, limit: int = 3500) -> Any:
    s = json.dumps(payload, ensure_ascii=False, default=str)
    return payload if len(s) <= limit else s[:limit] + "…(생략)"


LANG_WORDS = {"영어": "en", "english": "en", "일본어": "ja", "중국어": "zh", "한국어": "ko", "스페인어": "es",
              "프랑스어": "fr", "독일어": "de", "베트남어": "vi"}


def is_guard_question(text: str) -> bool:
    """'내 한도가 얼마야?', '이번 대화 예산 얼마 남았어?' — answered from the guard, no paid skill."""
    return bool(_GUARD_Q.search(text)) and not _SKILL_Q.search(text.lower())


def policy_lines(pol: dict[str, Any]) -> list[str]:
    try:
        return describe_policy(pol) if pol else []
    except Exception:  # noqa: BLE001 - a partial policy view must not break the agent
        return []


def policy_scope_text(pol: dict[str, Any]) -> str:
    lines = [x for x in policy_lines(pol) if x.startswith(("스킬 범위", "결제 경로", "시간대"))]
    return " / ".join(lines) or "제한 없음"


def compose_guard_answer(st: dict[str, Any]) -> str:
    pol, w, b = st.get("policy") or {}, st.get("wallet") or {}, st.get("session_budget") or {}
    usdc = next((x.get("balance") for x in w.get("balances") or [] if x.get("coin") == "USDC"), None)
    lines = ["**지출 정책 가드 상태** (이 에이전트에 내장, 서명 직전에 검사)", ""]
    if w.get("frozen"):
        lines.append("- ⛔ 지갑이 **동결**되어 모든 결제 서명이 차단됩니다.")
    lines.append(f"- 건당 한도 ${pol.get('max_per_tx_usd') or '-'} · 일일 한도 ${pol.get('daily_limit_usd') or '-'}"
                 f" · 승인 기준 {('$' + pol['require_approval_over_usd']) if pol.get('require_approval_over_usd') else '없음'}")
    for line in st.get("policy_summary") or []:
        if line.startswith(("스킬 범위", "결제 경로", "시간대")):
            lines.append(f"- {line}")
    lines.append(f"- 최근 24시간 지출 ${w.get('spent_24h_usd') or '0'}" + (f" · 잔액 {usdc} USDC" if usdc else ""))
    if b:
        lines.append(f"- 이번 대화 예산 ${b.get('limit_usd')} 중 ${b.get('spent_usd')} 사용, ${b.get('remaining_usd')} 남음")
    pending = st.get("pending_approvals") or []
    if pending:
        lines.append(f"- 승인 대기 {len(pending)}건: " + "; ".join(f"${p.get('amount_usd')}" for p in pending))
    blocked = [d for d in st.get("recent_decisions") or [] if d.get("result") == "deny"]
    if blocked:
        lines.append(f"- 최근 차단: {blocked[0].get('summary')}")
    lines += ["", "정책 변경·동결·승인은 사람만 할 수 있습니다. **지출 정책** 화면(/policy)에서 말로 정하거나 직접 조정하세요."]
    return "\n".join(lines)


def route_intent(text: str) -> tuple[str, dict[str, Any]] | None:
    t = text.strip()
    low = t.lower()
    quoted = re.findall(r"[\"'“‘「](.+?)[\"'”’」]", t)
    if re.search(r"번역|translate", low):
        target = next((v for k, v in LANG_WORDS.items() if k in low), "en" if re.search(r"[가-힣]", quoted[0] if quoted else t) else "ko")
        body = quoted[0] if quoted else re.sub(r"(을|를)?\s*(영어|일본어|중국어|한국어|스페인어|프랑스어|독일어|베트남어)?\s*(로|으로)?\s*번역(해\s*줘|해줘|해 주세요|해주세요)?\.?$", "", t).strip()
        return "translator", {"text": body or t, "target_lang": target}
    if re.search(r"그려|그림|이미지|image|draw|일러스트|포스터", low):
        quality = "ultra" if re.search(r"포스터|4k|초고화질|ultra", low) else "hd" if re.search(r"hd|고화질", low) else "standard"
        prompt = quoted[0] if quoted else re.sub(r"(그려\s*줘|그려줘|그려 주세요|이미지(를)?\s*(만들어|생성해)\s*줘?)", "", t).strip()
        return "image-gen", {"prompt": prompt or t, "quality": quality}
    if re.search(r"요약|summar", low) and len(t) > 60:
        body = quoted[0] if quoted else re.sub(r"^.*?(요약해\s*줘|요약해줘|요약)[:：]?", "", t).strip() or t
        return "summarizer", {"text": body}
    if re.search(r"^(안녕|hi|hello|고마워|감사)", low) and len(t) < 20:
        return None
    query = quoted[0] if quoted else re.sub(r"(검색해\s*줘|찾아\s*줘|알려\s*줘|에 대해|뭐야\??|무엇인가요\??)", "", t).strip()
    return "web-search", {"query": query or t, "depth": "basic"}


def compose_fallback_answer(agent_id: str, rec: dict[str, Any]) -> str:
    if rec.get("status") != "succeeded":
        d = rec.get("decision") or {}
        why = "; ".join(f"{v.get('name') or v.get('code')}: {v.get('detail')}" for v in d.get("violations") or []) \
            or rec.get("error") or rec.get("status")
        return f"⚠️ `{agent_id}` 호출이 완료되지 않았습니다 — {why}"
    r = rec.get("result") or {}
    paid = (rec.get("receipt") or {}).get("amountUsd")
    tail = f"\n\n— 사용한 스킬: {rec.get('title')} / 결제 합계 ${paid} (HSP 영수증 기준)"
    if agent_id == "translator":
        return f"**번역 결과 ({r.get('target_lang')})**\n\n{r.get('translation')}{tail}"
    if agent_id == "image-gen":
        return f"요청하신 이미지를 생성했습니다.\n\n![{r.get('prompt')}]({r.get('image_url')}){tail}"
    if agent_id == "summarizer":
        return f"**요약**\n\n{r.get('summary')}{tail}"
    if agent_id == "web-search":
        items = r.get("results") or []
        lines = [f"- [{i['title']}]({i['url']}) — {i.get('snippet') or i.get('extract', '')[:120]}" for i in items[:5]]
        return f"**'{r.get('query')}' 검색 결과** ({r.get('source')})\n\n" + "\n".join(lines) + tail
    return f"```json\n{json.dumps(r, ensure_ascii=False, indent=2)[:1500]}\n```{tail}"
