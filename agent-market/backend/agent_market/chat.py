"""Delego conversations and agent runs: the Delego web app (``/delego``), the OpenAI-compatible agent model and
Delego's own A2A endpoint (``/a2a/delego``, run source ``a2a``).

A run executes ``UserAgent.run`` in a background task (so a dropped SSE connection never interrupts a payment)
and fans its events out to any number of listeners: the OpenAI-compatible SSE stream
(``POST /v1/chat/completions`` with ``model="agent-market/auto"``) or the polling endpoint
(``GET /api/v1/chat/runs/{id}``).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, dumps, loads
from hspkit.runtime import HspRuntime
from hspkit.util import iso_now, new_id

from .agent import UserAgent
from .migrate_en import NEW_CONVERSATION_OLD

log = logging.getLogger("agent_market.chat")

# replayed by the chat UI after a reload: cards (tool_call → tool_result with steps), the review Delego wrote for a
# purchase, inspector (a2a, mcp, llm), totals
PERSISTED = {"assistant", "tool_call", "tool_result", "review", "a2a", "mcp", "llm", "spend", "error"}


class ChatService:
    def __init__(self, db: Database, rt: HspRuntime, agent: UserAgent):
        self.db = db
        self.rt = rt
        self.agent = agent
        self.runs: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ sessions
    async def create_session(self, user: dict[str, Any], title: str | None, budget_usd: str) -> dict[str, Any]:
        sid = new_id("chat")
        scope = f"chat:{sid}"
        budget = fmt_amount(to_decimal(budget_usd))
        assert self.rt.guard
        await self.rt.guard.create_budget(user["wallet_id"], scope, budget, label=f"Conversation {title or sid[-6:]}",
                                          ttl_sec=7 * 24 * 3600)
        self.db.insert("chat_sessions", {"id": sid, "user_id": user["id"], "title": title or "New conversation",
                                         "budget_usd": budget, "scope_id": scope, "created_at": iso_now(),
                                         "updated_at": iso_now()})
        return self.session(sid, user["id"])  # type: ignore[return-value]

    async def ephemeral_scope(self, user: dict[str, Any], budget_usd: str, label: str) -> str:
        """Per-request budget scope for API callers that do not use a chat session."""
        scope = f"api:{new_id('b')}"
        assert self.rt.guard
        await self.rt.guard.create_budget(user["wallet_id"], scope, fmt_amount(to_decimal(budget_usd)), label=label,
                                          ttl_sec=3600)
        return scope

    def session(self, sid: str, user_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM chat_sessions WHERE id = ? AND user_id = ?", (sid, user_id))

    def sessions(self, user_id: str) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM chat_sessions WHERE user_id = ? ORDER BY updated_at DESC", (user_id,))

    def messages(self, sid: str) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id", (sid,))
        for r in rows:
            r["data"] = loads(r["data"], None)
        return rows

    def history(self, sid: str) -> list[dict[str, Any]]:
        return [{"role": m["role"], "content": m["content"] or ""} for m in self.messages(sid)
                if m["role"] in ("user", "assistant")]

    def delete_session(self, sid: str, user_id: str) -> None:
        self.db.execute("DELETE FROM chat_messages WHERE session_id = ?", (sid,))
        self.db.execute("DELETE FROM chat_sessions WHERE id = ? AND user_id = ?", (sid, user_id))

    def running_run(self, sid: str) -> str | None:
        return next((r["id"] for r in self.runs.values() if r["session_id"] == sid and r["status"] == "running"), None)

    # ------------------------------------------------------------ runs
    def start(self, user: dict[str, Any], *, text: str, session: dict[str, Any] | None = None, scope_id: str | None = None,
              history: list[dict[str, Any]] | None = None, approval_wait: float = 180, source: str = "ui") -> dict[str, Any]:
        sid = session["id"] if session else None
        if sid and self.running_run(sid):
            raise RuntimeError("An agent is already working in this conversation")
        rid = new_id("run")
        run: dict[str, Any] = {"id": rid, "session_id": sid, "user_id": user["id"], "status": "running", "events": [],
                               "result": None, "source": source, "created_at": iso_now(), "changed": asyncio.Event()}
        self.runs[rid] = run
        if session:
            if history is None:
                history = self.history(sid)  # type: ignore[arg-type]
            self.db.insert("chat_messages", {"session_id": sid, "run_id": rid, "role": "user", "content": text,
                                             "created_at": iso_now()})
            # still untitled: the default title (or the Korean default title stored by older versions)
            if session["title"] in (None, "", "New conversation", NEW_CONVERSATION_OLD):
                self.db.update("chat_sessions", "id", sid, {"title": text[:30]})
            scope_id = scope_id or session["scope_id"]
        run["task"] = asyncio.create_task(self._run(user, run, scope_id, history or [], text, approval_wait))
        if len(self.runs) > 300:
            for k in [k for k, r in self.runs.items() if r["status"] != "running"][:100]:
                self.runs.pop(k, None)
        return run

    def get_run(self, rid: str, user_id: str, after: int = 0) -> dict[str, Any] | None:
        run = self.runs.get(rid)
        if not run or run["user_id"] != user_id:
            return None
        return {"id": rid, "status": run["status"], "events": run["events"][after:], "next": len(run["events"]),
                "mode": run.get("mode"), "session_id": run["session_id"]}

    async def follow(self, run: dict[str, Any], after: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Yield the run's events as they happen (until the run finishes)."""
        i = after
        while True:
            while i < len(run["events"]):
                yield run["events"][i]
                i += 1
            if run["status"] != "running":
                return
            run["changed"].clear()
            if i < len(run["events"]):
                continue
            try:
                await asyncio.wait_for(run["changed"].wait(), timeout=15)
            except TimeoutError:
                yield {"type": "keepalive"}

    def _emit(self, run: dict[str, Any], ev: dict[str, Any]) -> None:
        ev = {**ev, "at": iso_now(), "seq": len(run["events"])}
        run["events"].append(ev)
        run["changed"].set()
        if run["session_id"] and ev.get("type") in PERSISTED:
            self.db.insert("chat_messages", {"session_id": run["session_id"], "run_id": run["id"],
                                             "role": "assistant" if ev["type"] == "assistant" else "event",
                                             "content": ev.get("content") if ev["type"] == "assistant" else ev.get("type"),
                                             "data": dumps(ev), "created_at": iso_now()})

    async def _run(self, user: dict[str, Any], run: dict[str, Any], scope_id: str | None, history: list[dict[str, Any]],
                   text: str, approval_wait: float) -> None:
        result: dict[str, Any] | None = None
        try:
            result = await self.agent.run(user=user, scope_id=scope_id, history=history, text=text,
                                          emit=lambda ev: self._emit(run, ev), approval_wait=approval_wait,
                                          channel="a2a" if run["source"] == "a2a" else "chat")
            run["mode"] = result.get("mode")
            self._emit(run, {"type": "assistant", "content": result["answer"], "model": result.get("mode"),
                             "usage": result.get("usage")})
        except Exception as e:  # noqa: BLE001
            log.exception("chat run failed")
            self._emit(run, {"type": "error", "text": f"Agent error: {e}"})
            result = {"answer": f"Agent error: {e}", "calls": [], "receipts": [], "total_usd": "0.00", "mode": "error"}
        finally:
            run["result"] = result
            calls = (result or {}).get("calls") or []
            spent = [{"call_id": c["call_id"], "agent": c.get("title"), "agent_id": c.get("agent_id"),
                      "amount": (c.get("receipt") or {}).get("amountUsd"), "tx_hash": (c.get("receipt") or {}).get("txHash"),
                      "flow_id": (c.get("receipt") or {}).get("flowId"), "status": c.get("status"),
                      "refunded": bool((c.get("refund") or {}).get("tx_hash"))}
                     for c in calls if (c.get("receipt") or {}).get("amountUsd")]
            if spent:
                self._emit(run, {"type": "spend", "items": spent, "total": (result or {}).get("total_usd")})
            try:
                snap = await self.agent.wallet_snapshot(user, scope_id)
                self._emit(run, {"type": "budget", "budget": snap.get("budget"),
                                 "wallet": {k: (snap.get("wallet") or {}).get(k) for k in ("balances", "spent_24h_usd")}})
            except Exception:  # noqa: BLE001
                pass
            if run["session_id"]:
                self.db.update("chat_sessions", "id", run["session_id"], {"updated_at": iso_now()})
            run["status"] = "done"
            self._emit(run, {"type": "done", "mode": run.get("mode")})
