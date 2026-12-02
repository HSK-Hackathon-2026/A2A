"""Paid calls on behalf of a logged-in user (web console, chat agent, MCP).

The user agent acts as an independent x402 client: it calls the public invoke endpoint
over HTTP, receives 402 + Cart Mandate, asks the Spend Guard to sign/pay with the user's
custodied wallet, then retries with ``X-HSP-Payment``. Every step is recorded as events.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.runtime import HspRuntime
from hspkit.util import iso_now, new_id
from hspkit.x402 import PaymentFailed, PriceExceeded

from .market import Market

log = logging.getLogger("agent_market.calls")

EventCb = Callable[[dict[str, Any]], Awaitable[None] | None]


class CallJobs:
    def __init__(self, market: Market, rt: HspRuntime, self_url: str):
        self.market = market
        self.rt = rt
        self.self_url = self_url.rstrip("/")
        self.jobs: dict[str, dict[str, Any]] = {}

    async def run_call(self, user: dict[str, Any], agent_id: str, input_: dict[str, Any], *,
                       max_price_usd: str | None = None, scope_id: str | None = None, client: str = "web",
                       on_event: EventCb | None = None, approval_wait: float = 0) -> dict[str, Any]:
        a = self.market.agent(agent_id)
        events: list[dict[str, Any]] = []

        async def cb(ev: dict[str, Any]) -> None:
            events.append(ev)
            if on_event:
                r = on_event(ev)
                if asyncio.iscoroutine(r):
                    await r

        if not user.get("wallet_id"):
            return {"status": "error", "error": "The user has no wallet", "events": events}
        pc = self.rt.paying_client(user["wallet_id"], agent=f"{client}:{user['username']}", scope_id=scope_id,
                                   on_event=cb, purpose="agent-call")
        out: dict[str, Any] = {"agent": {"id": a["id"], "name": a["name"], "icon": a["icon"]}, "input": input_,
                               "events": events}
        try:
            res = await pc.request("POST", f"{self.self_url}/api/v1/agents/{agent_id}/invoke",
                                   json_body={"input": input_, "consumer": user["username"], "client": client},
                                   max_price_usd=max_price_usd, approval_wait_sec=approval_wait, label=a["name"])
        except PaymentBlocked as e:
            d = e.decision
            out.update({"status": "blocked", "error": d.get("summary"), "decision": _decision_brief(d)})
            return out
        except ApprovalPending as e:
            d = e.decision
            if d.get("execution_status") == "rejected":      # waited, then withdrew the approval request
                out.update({"status": "approval_timeout", "error": "Approval timed out — request withdrawn",
                            "decision": _decision_brief(d)})
            else:
                out.update({"status": "approval_pending", "error": "Waiting for human approval", "decision": _decision_brief(d)})
            return out
        except PriceExceeded as e:
            out.update({"status": "price_exceeded", "error": f"Price ${e.amount} exceeds the price cap ${e.limit}"})
            return out
        except PaymentFailed as e:
            out.update({"status": "payment_failed", "error": str(e)})
            return out
        except GuardError as e:
            out.update({"status": "error", "error": str(e)})
            return out
        body = res.data if isinstance(res.data, dict) else {"raw": res.data}
        out["decision"] = _decision_brief(res.decision) if res.decision else None
        out["receipt"] = body.get("receipt") or res.receipt
        out["invocation_id"] = body.get("invocation_id")
        out["quote"] = body.get("quote")
        if res.status_code == 200:
            out.update({"status": "succeeded", "result": body.get("result"), "duration_ms": body.get("duration_ms")})
        elif res.status_code == 502:
            out.update({"status": "agent_failed", "error": body.get("message"), "refund": body.get("refund")})
        elif not res.paid:
            out.update({"status": "free" if res.status_code < 400 else "error", "result": body,
                        "error": (body.get("detail") or body.get("message")) if res.status_code >= 400 else None})
        else:
            out.update({"status": "error", "error": body.get("error") or body.get("message") or f"HTTP {res.status_code}"})
        return out

    def start(self, user: dict[str, Any], agent_id: str, input_: dict[str, Any], **kw: Any) -> dict[str, Any]:
        cid = new_id("call")
        job: dict[str, Any] = {"id": cid, "user_id": user["id"], "status": "running", "events": [], "created_at": iso_now(),
                               "agent_id": agent_id}
        self.jobs[cid] = job

        async def runner() -> None:
            try:
                res = await self.run_call(user, agent_id, input_, on_event=lambda ev: job["events"].append(ev), **kw)
                job.update({k: v for k, v in res.items() if k != "events"})
            except Exception as e:  # noqa: BLE001
                log.exception("call job failed")
                job.update({"status": "error", "error": str(e)})
            job["finished_at"] = iso_now()

        job["task"] = asyncio.create_task(runner())
        if len(self.jobs) > 500:
            for k in list(self.jobs)[:100]:
                self.jobs.pop(k, None)
        return self.public(job)

    def get(self, cid: str, user_id: str) -> dict[str, Any] | None:
        job = self.jobs.get(cid)
        if not job or job["user_id"] != user_id:
            return None
        return self.public(job)

    @staticmethod
    def public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if k != "task"}


def _decision_brief(d: dict[str, Any] | None) -> dict[str, Any] | None:
    if not d:
        return None
    return {k: d.get(k) for k in ("decision_id", "result", "summary", "violations", "checks", "approval_id",
                                  "execution_status", "amount_usd", "merchant_name", "tx_hash", "flow_id", "signature",
                                  "mandate_hash")}
