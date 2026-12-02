"""Delego — the user's AI agent. It thinks with an LLM over the OpenAI-compatible Chat Completions API and delegates
the work it cannot do itself to AgentPort agents over A2A, paying each task through its built-in spend-policy guard.

Per turn Delego
1. discovers the agents listed in the AgentPort A2A registry (one Agent Card each: skill, price list, input schema)
   and exposes them to the LLM as functions (``delegate_*``),
2. for every delegation sends A2A ``message/send``; the agent answers ``input-required`` with the x402
   ``payment-required`` (the HSP order it opened for the call); the built-in Spend Guard runs the pre-signature
   checks, the spend policy and the conversation budget, signs the EIP-3009 authorization and HSP submits it on the
   payment chain; Delego then sends ``payment-submitted`` on the same task and gets the result as an artifact with
   the receipt (``payment_unconfirmed`` while HSP has not confirmed the payment: never paid again),
3. answers with results only from completed tasks; the spend footer is computed from real HSP receipts.

The Spend Guard is part of Delego but outside the model's control: the model gets one read-only tool
(``spend_guard_status``); policy changes, the wallet freeze and approvals are human-only actions in the UI.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from typing import Any

import httpx
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.guard_client import GuardError
from hspkit.llm import LlmClient, LlmUnavailable, tool_message, tool_spec
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer
from hspkit.runtime import HspRuntime
from hspkit.util import new_id

from . import a2a
from .a2a import A2AClient, RpcError
from .policy_nl import describe as describe_policy

log = logging.getLogger("agent_market.agent")

MAX_STEPS = 7
MAX_PAID_CALLS = 4
DELEGATE_PREFIX = "delegate_"

SYSTEM = """You are Delego, an AI agent that takes care of the user's tasks. Work you cannot do yourself (up-to-date information, translation, image generation, summarizing long documents and so on) you delegate to specialist agents listed on AgentPort over the A2A protocol (the delegate_* tools). Every delegation is paid through the A2A x402 flow (payment-required → spend-policy guard → wallet signature → HSP on-chain settlement → payment-submitted → result).
Rules:
1. Never handle translation, image generation, web search or document summaries yourself: always delegate them with the right delegate_* tool. Answer only greetings, small talk and simple arithmetic yourself.
2. Read the price lists in the tool descriptions and pick the cheapest agent and option that is good enough (e.g. use the cheaper translation agent when there is one).
3. Follow each tool's input schema exactly.
4. Try the options the user asked for (tier, quality, …) as they are. Do not decide yourself whether a payment is allowed — leave it to the spend-policy guard, which checks limits, budget, recipient and expiry before signing. If a payment is blocked, explain why and suggest a cheaper alternative, but do not retry until the user asks.
5. Use only what the delegated agents returned. Show images exactly as ![description](image_url) with the image_url from the result, and never invent URLs, translations, search results or amounts. Add source links to search results.
6. Reply concisely in English. Do not write payment or total lines yourself — the system appends them from real receipts.
7. The spend-policy guard is built into Delego. When asked about limits, the conversation budget, today's spending, pending approvals or recent blocks, check with the spend_guard_status tool (free, read-only) and answer. Only the human can change the policy, freeze the wallet or approve payments, on Delego's Spend policy and Wallet pages — point them there when asked.
8. Respect the spending scope (agent and category rules) and method (payment channels and allowed hours) the user set. Do not delegate to agents the user blocked: use an allowed alternative, or say the Spend policy page can change it. Before delegating to an agent that needs approval, say that the payment will wait for human approval.

Conversation budget: ${budget} (remaining ${remaining}). Wallet policy: up to ${max_tx} per transaction, human approval above {approval}.
Spending scope and method set by the user: {scope}"""

GUARD_TOOL = tool_spec("spend_guard_status",
                       "Check the built-in spend-policy guard (free, read-only): wallet balance and freeze state, the policy "
                       "(per-transaction and daily limits, approval threshold, allowed merchants), this conversation's budget, "
                       "24-hour spending, payments awaiting approval, and this conversation's recent guard decisions and block reasons.",
                       {}, [])
GUARD_TOOL_NAMES = {"spend_guard_status", "wallet_status"}
SCOPE_LINES = ("Agent scope", "Payment channels", "Allowed hours")
_GUARD_Q = re.compile(r"\b(?:limits?|budget|spend(?:ing|t)?|guard|approvals?|threshold|polic(?:y|ies)|balance|frozen|freeze|"
                      r"how much (?:did|have|is) .{0,20}(?:spent|left|remaining))\b", re.I)
_SKILL_Q = re.compile(r"\b(?:translat\w*|draw|paint|image|picture|illustrat\w*|summar\w*|search|look up|find)\b", re.I)


def delegate_name(agent_id: str) -> str:
    return DELEGATE_PREFIX + agent_id.replace("-", "_")


def card_agent_id(card: dict[str, Any]) -> str:
    return str(a2a.card_extension(card, a2a.PRICING_EXTENSION).get("agentId")
               or ((card.get("skills") or [{}])[0]).get("id") or card.get("name"))


def openai_tool(card: dict[str, Any]) -> dict[str, Any]:
    """A2A Agent Card → OpenAI function definition (price list stays in the description for the model)."""
    p = a2a.card_extension(card, a2a.PRICING_EXTENSION)
    skill = (card.get("skills") or [{}])[0]
    desc = (f"[A2A delegation · paid {p.get('priceSummary') or ''} · provider {p.get('provider') or '-'}] "
            f"{skill.get('description') or card.get('description') or ''} "
            "Delegated over A2A and paid per task via x402/HSP; the spend-policy guard may block over-limit payments.")
    params = p.get("inputSchema") or {"type": "object", "properties": {}}
    return {"type": "function", "function": {"name": delegate_name(card_agent_id(card)), "description": desc[:1024],
                                             "parameters": params}}


class UserAgent:
    """Delego's agent loop (the class name is kept for the OpenAI-compatible agent model and the tests)."""

    def __init__(self, llm: LlmClient, rt: HspRuntime, agentport_url: str, auth: Any = None):
        self.llm = llm
        self.rt = rt
        self.agentport_url = agentport_url.rstrip("/")
        # agent_market.auth.Auth: AgentPort's paid A2A tasks are ordered for an account, so each run calls AgentPort
        # with a short-lived call token of the user it works for (the user's custodial wallet pays)
        self.auth = auth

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
            "guard": "Delego's built-in spend-policy guard — checks the policy right before signing",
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
            "human_only": "Only the human can change the policy, freeze the wallet or approve payments, on Delego's "
                          "Spend policy and Wallet pages",
        }

    async def run(self, *, user: dict[str, Any], scope_id: str | None, history: list[dict[str, Any]], text: str,
                  emit: Any, approval_wait: float = 180, channel: str = "chat") -> dict[str, Any]:
        calls: list[dict[str, Any]] = []
        cur: dict[str, Any] = {"call_id": None, "steps": []}

        def on_payment(ev: dict[str, Any]) -> None:
            cur["steps"].append(ev)
            emit({"type": "payment", "call_id": cur["call_id"], **ev})

        def on_message(m: dict[str, Any]) -> None:
            emit({"type": "a2a", "call_id": cur["call_id"], **m})

        def on_approval(d: dict[str, Any]) -> None:
            emit({"type": "approval_required", "call_id": cur["call_id"], "approval_id": d.get("approval_id"),
                  "decision_id": d.get("decision_id"), "amount_usd": d.get("amount_usd"), "summary": d.get("summary"),
                  "wait_sec": int(approval_wait)})

        assert self.rt.guard
        # the payment channel is where the request came from: Delego's own conversation UI/API ("chat") or an external
        # agent that called Delego over A2A ("a2a") — never something the model or a request body can choose
        payer = GuardPayer(self.rt.guard, user["wallet_id"], scope_id=scope_id, agent=f"{channel}:{user['username']}",
                           purpose="agent-call", approval_wait_sec=approval_wait, on_approval=on_approval)
        token = self.auth.call_token(user["id"], ttl_sec=approval_wait + 1800) if self.auth is not None else None
        try:
            return await self._run(user, scope_id, history, text, emit, payer, on_message, on_payment, calls, cur,
                                   {"Authorization": f"Bearer {token}"} if token else {})
        finally:
            if token:
                self.auth.drop_call_token(token)

    async def _run(self, user: dict[str, Any], scope_id: str | None, history: list[dict[str, Any]], text: str, emit: Any,
                   payer: GuardPayer, on_message: Any, on_payment: Any, calls: list[dict[str, Any]],
                   cur: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        client = A2AClient(self.agentport_url, on_message=on_message, headers=headers)
        emit({"type": "status", "text": "Looking up agents in the AgentPort A2A registry…"})
        try:
            cards = await client.discover()
        except (httpx.HTTPError, ValueError) as e:
            emit({"type": "error", "text": f"Could not reach the AgentPort registry: {e}"})
            cards = []
        ctx = {"a2a": client, "payer": payer, "user": user, "scope_id": scope_id,
               "skills": {delegate_name(card_agent_id(c)): c for c in cards}, "calls": calls, "cur": cur, "emit": emit,
               "on_payment": on_payment}
        if await self.llm.available():
            try:
                return await self._llm_loop(ctx, history, text)
            except LlmUnavailable as e:
                emit({"type": "error", "text": f"LLM call failed → switching to the rule-based fallback: {e}"})
        return await self._fallback(ctx, text)

    # ------------------------------------------------------------------ one delegated (paid) A2A task
    async def _call_skill(self, ctx: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
        emit = ctx["emit"]
        card: dict[str, Any] | None = ctx["skills"].get(name)
        p = a2a.card_extension(card, a2a.PRICING_EXTENSION) if card else {}
        price = p.get("pricing") or {}
        agent_id = card_agent_id(card) if card else name[len(DELEGATE_PREFIX):].replace("_", "-")
        title = (card or {}).get("name") or name
        call_id = new_id("c")
        ctx["cur"].update({"call_id": call_id, "steps": []})
        price_view = {"from": price.get("fromUsd"), "to": price.get("toUsd"), "list": price.get("priceList")}
        base = {"call_id": call_id, "tool": name, "agent_id": agent_id, "title": title, "protocol": "a2a",
                "agent_url": (card or {}).get("url")}
        emit({"type": "tool_call", **base, "arguments": args, "price": price_view})
        if not card:
            rec = {**base, "status": "error", "error": f"AgentPort has no agent '{agent_id}'", "steps": [],
                   "arguments": args, "price": price_view, "mode": "a2a"}
            ctx["calls"].append(rec)
            emit({"type": "tool_result", **rec})
            return rec
        try:
            out = await ctx["a2a"].delegate(card, args, ctx["payer"], on_event=ctx["on_payment"])
            rec = record_from_task(base, out)
        except (RpcError, httpx.HTTPError) as e:
            log.info("a2a delegation failed: %s", e)
            rec = {**base, "status": "invalid_input" if isinstance(e, RpcError) and e.code == a2a.INVALID_PARAMS else "error",
                   "error": str(e), "mode": "a2a"}
        except Exception as e:  # noqa: BLE001 - surface to the model and the UI
            log.exception("a2a delegation crashed")
            rec = {**base, "status": "error", "error": str(e), "mode": "a2a"}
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
                               max_tx=pol.get("max_per_tx_usd", "?"), approval=(("$" + pol["require_approval_over_usd"])
                                         if pol.get("require_approval_over_usd") else "none"),
                               scope=policy_scope_text(pol))
        tools = [openai_tool(t) for t in ctx["skills"].values()] + [GUARD_TOOL]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages += [{"role": m["role"], "content": strip_spend_footer(m.get("content") or "")} for m in history[-8:]
                     if m.get("role") in ("user", "assistant")]
        messages.append({"role": "user", "content": text})
        paid = 0
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        for step in range(MAX_STEPS):
            emit({"type": "status", "text": "Thinking…" if step == 0 else "Reviewing the results…"})
            res = await self.llm.chat(messages, tools=tools, temperature=0.2)
            usage["prompt_tokens"] += res.prompt_tokens
            usage["completion_tokens"] += res.eval_tokens
            emit({"type": "llm", "step": step + 1, "model": self.llm.model, "elapsed": round(res.elapsed, 2),
                  "tool_calls": [{"name": c.name, "arguments": c.arguments} for c in res.tool_calls],
                  "api": self.llm.info().get("api")})
            if not res.tool_calls:
                answer = sanitize_answer(res.content.strip() or "(no answer)", ctx["calls"])
                return self._finish(ctx, answer, self.llm.model, usage)
            messages.append(res.raw.get("message") or {"role": "assistant", "content": res.content})
            for tc in res.tool_calls:
                if tc.name in GUARD_TOOL_NAMES:
                    payload: Any = await self.guard_status(ctx["user"], ctx["scope_id"])
                    emit({"type": "status", "text": "Checking the Spend Guard…"})
                elif tc.name in ctx["skills"]:
                    if paid >= MAX_PAID_CALLS:
                        payload = {"status": "refused", "error": f"At most {MAX_PAID_CALLS} paid delegations per request"}
                    else:
                        paid += 1
                        args = tc.arguments if isinstance(tc.arguments, dict) else {}
                        args.pop("_raw", None)
                        rec = await self._call_skill(ctx, tc.name, args)
                        payload = llm_payload(rec)
                else:
                    payload = {"status": "error", "error": f"unknown tool {tc.name}"}
                messages.append(tool_message(tc.name, _shrink(payload), tc.id))
        return self._finish(ctx, "Stopped: too many steps. Please split the request and try again.", self.llm.model, usage)

    # ------------------------------------------------------------------ deterministic fallback
    async def _fallback(self, ctx: dict[str, Any], text: str) -> dict[str, Any]:
        if is_guard_question(text):
            status = await self.guard_status(ctx["user"], ctx["scope_id"])
            return self._finish(ctx, compose_guard_answer(status), "rule-based-fallback", None)
        plan = route_intent(text)
        if plan is None:
            return self._finish(ctx, "Hi, I'm Delego. Ask me for a search, a translation, an image or a summary: I find "
                                     "the right AgentPort agent, delegate the task over A2A and pay within your spend policy. "
                                     "(LLM offline: rule-based mode)", "rule-based-fallback", None)
        agent_id, input_ = plan
        name = delegate_name(agent_id)
        if name not in ctx["skills"]:
            return self._finish(ctx, f"AgentPort has no `{agent_id}` agent.", "rule-based-fallback", None)
        rec = await self._call_skill(ctx, name, input_)
        return self._finish(ctx, compose_fallback_answer(agent_id, rec), "rule-based-fallback", None)

    def _finish(self, ctx: dict[str, Any], answer: str, mode: str, usage: dict[str, int] | None) -> dict[str, Any]:
        receipts = [c["receipt"] for c in ctx["calls"] if c.get("receipt")]
        return {"answer": answer, "mode": mode, "calls": ctx["calls"], "receipts": receipts,
                "total_usd": mp.total_usd(receipts), "usage": usage}


# ====================================================================== helpers
def record_from_task(base: dict[str, Any], out: dict[str, Any]) -> dict[str, Any]:
    """Delegation outcome (final A2A task + the payer's decision) → the record the UI and the model see."""
    task = out.get("task") or {}
    res = out.get("pay")
    meta = a2a.status_metadata(task)
    state = (task.get("status") or {}).get("state")
    data = a2a.artifact_data(task) or {}
    rec: dict[str, Any] = {
        **base, "mode": "a2a", "receipt": meta.get(a2a.META_RECEIPT),
        "settlement": (meta.get(a2a.X402_RECEIPTS) or [None])[0], "refund": meta.get(a2a.META_REFUND),
        "decision": mp.decision_view(res.decision) if res is not None and res.decision else None,
        "a2a": {"taskId": task.get("id"), "contextId": task.get("contextId"), "state": state,
                "paymentStatus": meta.get(a2a.X402_STATUS)},
    }
    if state == "completed":
        rec.update({"status": "succeeded", "result": data.get("result"), "text": a2a.artifact_text(task)[:4000],
                    "invocation_id": data.get("invocationId"), "duration_ms": data.get("durationMs")})
    elif meta.get(a2a.X402_STATUS) == a2a.PAYMENT_PENDING:   # paid (or maybe), HSP has not confirmed it yet
        rec.update({"status": "payment_unconfirmed", "error": a2a.status_text(task)[:600],
                    "invocation_id": (mp.hsp_ref(out["required"]).get("paymentId") if out.get("required") else None)})
    elif res is not None and not res.submitted:              # the guard (or the client cap) refused to pay
        rec.update({"status": res.status, "error": res.message})
        if (res.decision or {}).get("approval_id"):
            rec["approval_id"] = res.decision["approval_id"]
    else:
        rec.update({"status": str(meta.get(a2a.X402_ERROR) or state or "error"), "error": a2a.status_text(task)[:600]})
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
# footers written by the system (and, in older conversations, their Korean form) — never copied by the model
_SPEND_LINE_RE = re.compile(r"^\s*(?:[—–-]+\s*)?(?:\**\s*)?(?:Delegated to|Total paid|No paid delegation|"
                            r"\uc704\uc784\ud55c \uc5d0\uc774\uc804\ud2b8|\uc0ac\uc6a9\ud55c \uc2a4\ud0ac|"
                            r"\uacb0\uc81c \ud569\uacc4|\uc774\ubc88 \ub2f5\ubcc0\uc5d0\uc11c)[^\n]*$",
                            re.M | re.I)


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
        return m.group(0) if m.group(2) in media else f"*(no image — {m.group(1) or 'not generated'})*"

    out = strip_spend_footer(_IMG_RE.sub(_img, content))
    paid = [c for c in calls if (c.get("receipt") or {}).get("amountUsd") and c.get("status") in ("succeeded", mp.Codes.EXECUTION_FAILED)]
    if paid:
        total = sum((to_decimal(c["receipt"]["amountUsd"]) for c in paid), start=Decimal(0))
        names = ", ".join(dict.fromkeys(c.get("title") or c.get("tool") or "?" for c in paid))
        out += f"\n\n— Delegated to: {names} / Total paid ${fmt_amount(total)} (per HSP receipts)"
    else:
        out += "\n\n— No paid delegation in this answer"
    return out


def _shrink(payload: Any, limit: int = 3500) -> Any:
    s = json.dumps(payload, ensure_ascii=False, default=str)
    return payload if len(s) <= limit else s[:limit] + "…(truncated)"


LANG_WORDS = {"english": "en", "japanese": "ja", "chinese": "zh", "korean": "ko", "spanish": "es", "french": "fr",
              "german": "de", "vietnamese": "vi"}


def is_guard_question(text: str) -> bool:
    """'What are my limits?', 'How much budget is left in this conversation?' — answered from the guard, nothing paid."""
    return bool(_GUARD_Q.search(text)) and not _SKILL_Q.search(text)


def policy_lines(pol: dict[str, Any]) -> list[str]:
    try:
        return describe_policy(pol) if pol else []
    except Exception:  # noqa: BLE001 - a partial policy view must not break the agent
        return []


def policy_scope_text(pol: dict[str, Any]) -> str:
    lines = [x for x in policy_lines(pol) if x.startswith(SCOPE_LINES)]
    return " / ".join(lines) or "no restriction"


def compose_guard_answer(st: dict[str, Any]) -> str:
    pol, w, b = st.get("policy") or {}, st.get("wallet") or {}, st.get("session_budget") or {}
    usdc = next((x.get("balance") for x in w.get("balances") or [] if x.get("coin") == "USDC"), None)
    lines = ["**Spend Guard status** (built into Delego, checked right before signing)", ""]
    if w.get("frozen"):
        lines.append("- ⛔ The wallet is **frozen**: every payment signature is blocked.")
    thr = ("$" + pol["require_approval_over_usd"]) if pol.get("require_approval_over_usd") else "none"
    lines.append(f"- Per-transaction limit ${pol.get('max_per_tx_usd') or '-'} · daily limit ${pol.get('daily_limit_usd') or '-'}"
                 f" · approval threshold {thr}")
    for line in st.get("policy_summary") or []:
        if line.startswith(SCOPE_LINES):
            lines.append(f"- {line}")
    lines.append(f"- Spent in the last 24 hours ${w.get('spent_24h_usd') or '0'}" + (f" · balance {usdc} USDC" if usdc else ""))
    if b:
        lines.append(f"- This conversation's budget: ${b.get('spent_usd')} of ${b.get('limit_usd')} spent, "
                     f"${b.get('remaining_usd')} left")
    pending = st.get("pending_approvals") or []
    if pending:
        lines.append(f"- {len(pending)} awaiting approval: " + "; ".join(f"${p.get('amount_usd')}" for p in pending))
    blocked = [d for d in st.get("recent_decisions") or [] if d.get("result") == "deny"]
    if blocked:
        lines.append(f"- Last block: {blocked[0].get('summary')}")
    lines += ["", "Only you can change the policy, approve payments or freeze the wallet: describe or adjust the policy on "
                  "Delego's **Spend policy** page (/delego/policy), and approve or freeze on the **Wallet** page (/delego/wallet)."]
    return "\n".join(lines)


def route_intent(text: str) -> tuple[str, dict[str, Any]] | None:
    t = text.strip()
    low = t.lower()
    quoted = re.findall(r"[\"'“‘「](.+?)[\"'”’」]", t)
    if re.search(r"\btranslat\w*", low):
        named = re.search(r"\b(?:into|to|in)\s+(english|japanese|chinese|korean|spanish|french|german|vietnamese)\b", low)
        source = quoted[0] if quoted else t
        target = LANG_WORDS[named.group(1)] if named else ("en" if re.search(r"[^\x00-\x7f]", source) else "ko")
        body = quoted[0] if quoted else re.sub(r"^\s*(?:please\s+)?translate\s+|\s+(?:into|to|in)\s+\w+\s*[.!]?\s*$", "",
                                               t, flags=re.I).strip()
        return "translator", {"text": body or t, "target_lang": target}
    if re.search(r"\b(?:draw|paint|sketch|image|picture|illustrat\w*|poster|render)\b", low):
        quality = ("ultra" if re.search(r"\b(?:poster|4k|ultra)\b", low) else
                   "hd" if re.search(r"\b(?:hd|high[- ]?(?:quality|res(?:olution)?))\b", low) else "standard")
        prompt = quoted[0] if quoted else re.sub(r"^\s*(?:please\s+)?(?:draw|paint|sketch|render|make|create|generate)"
                                                 r"(?:\s+me)?(?:\s+(?:an?|the))?\s+(?:image|picture|drawing)?\s*(?:of\s+)?",
                                                 "", t, flags=re.I).strip()
        return "image-gen", {"prompt": prompt or t, "quality": quality}
    if re.search(r"\bsummar\w*", low) and len(t) > 60:
        body = quoted[0] if quoted else re.sub(r"^.*?\bsummar\w*(?:\s+(?:this|the following|it))?\s*[:：]?", "", t,
                                               flags=re.I).strip() or t
        return "summarizer", {"text": body}
    if re.search(r"^(?:hi|hello|hey|thanks|thank you)\b", low) and len(t) < 20:
        return None
    query = quoted[0] if quoted else re.sub(r"^\s*(?:please\s+)?(?:search(?:\s+for)?|look up|find(?:\s+out)?|"
                                            r"tell me about|what(?:'s| is| are))\s+|\?$", "", t, flags=re.I).strip()
    return "web-search", {"query": query or t, "depth": "basic"}


def compose_fallback_answer(agent_id: str, rec: dict[str, Any]) -> str:
    if rec.get("status") != "succeeded":
        d = rec.get("decision") or {}
        why = "; ".join(f"{v.get('name') or v.get('code')}: {v.get('detail')}" for v in d.get("violations") or []) \
            or rec.get("error") or rec.get("status")
        return f"⚠️ The task delegated to `{agent_id}` did not complete — {why}"
    r = rec.get("result") or {}
    paid = (rec.get("receipt") or {}).get("amountUsd")
    tail = f"\n\n— Delegated to: {rec.get('title')} / Total paid ${paid} (per HSP receipts)"
    if agent_id == "translator":
        return f"**Translation ({r.get('target_lang')})**\n\n{r.get('translation')}{tail}"
    if agent_id == "image-gen":
        return f"Here is the image you asked for.\n\n![{r.get('prompt')}]({r.get('image_url')}){tail}"
    if agent_id == "summarizer":
        return f"**Summary**\n\n{r.get('summary')}{tail}"
    if agent_id == "web-search":
        items = r.get("results") or []
        lines = [f"- [{i['title']}]({i['url']}) — {i.get('snippet') or i.get('extract', '')[:120]}" for i in items[:5]]
        return f"**Search results for '{r.get('query')}'** ({r.get('source')})\n\n" + "\n".join(lines) + tail
    return f"```json\n{json.dumps(r, ensure_ascii=False, indent=2)[:1500]}\n```{tail}"
