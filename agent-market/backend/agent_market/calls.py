"""Paid calls on behalf of a logged-in user (web console; also the MCP and OpenAI delegated calls).

The market acts as an independent client of its own public endpoint: it calls invoke over HTTP with a short-lived
call token of the account, receives 402 + the HSP order, asks the Spend Guard to pay that order with the user's
custodied wallet (pre-signature checks, spend policy, signature, HSP confirmation), then repeats the request with
``X-HSP-Payment``. Every step is recorded as an event.

A payment that may have moved but is not confirmed is never paid again: the job ends ``payment_unconfirmed`` with
its invocation id, and ``collect`` asks for the result later.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.runtime import HspRuntime
from hspkit.util import iso_now, new_id
from hspkit.x402 import PaymentFailed, PaymentUnconfirmed, PriceExceeded

from .auth import Auth
from .market import Market

log = logging.getLogger("agent_market.calls")

EventCb = Callable[[dict[str, Any]], Awaitable[None] | None]
# a 4xx/5xx answer to the order itself (nothing was paid) → job status; anything else is "error"
ORDER_ERRORS = {"over_credit_cap": "over_credit_cap"}


def _guard_message(e: GuardError) -> str:
    body = e.body if isinstance(e.body, dict) else {}
    detail = body.get("detail")
    if isinstance(detail, dict) and detail.get("message"):
        return str(detail["message"])
    if isinstance(detail, str):
        return detail
    return str(e)


class CallJobs:
    def __init__(self, market: Market, rt: HspRuntime, self_url: str, auth: Auth):
        self.market = market
        self.rt = rt
        self.auth = auth
        self.self_url = self_url.rstrip("/")
        self.jobs: dict[str, dict[str, Any]] = {}
        # sized for a public testnet: a payment takes tens of seconds, HSP's confirmation can take minutes
        self.payment_timeout = 180.0
        self.redeem_wait = 120.0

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

        out: dict[str, Any] = {"agent": {"id": a["id"], "name": a["name"], "icon": a["icon"]}, "input": input_,
                               "events": events}
        if not user.get("wallet_id"):
            return {**out, "status": "error", "error": "The user has no wallet"}
        token = self.auth.call_token(user["id"], ttl_sec=approval_wait + self.payment_timeout + self.redeem_wait + 120)
        pc = self.rt.paying_client(user["wallet_id"], agent=f"{client}:{user['username']}", scope_id=scope_id,
                                   on_event=cb, purpose="agent-call", timeout=self.payment_timeout,
                                   redeem_wait=self.redeem_wait, default_headers={"Authorization": f"Bearer {token}"})
        try:
            res = await pc.request("POST", f"{self.self_url}/api/v1/agents/{agent_id}/invoke",
                                   json_body={"input": input_, "consumer": user["username"], "client": client},
                                   max_price_usd=max_price_usd, approval_wait_sec=approval_wait, label=a["name"])
        except PaymentBlocked as e:
            d = e.decision
            out.update({"status": "blocked", "error": d.get("summary"), "decision": _decision_brief(d),
                        "invocation_id": _invocation_of(events)})
            return out
        except ApprovalPending as e:
            d = e.decision
            if d.get("execution_status") == "rejected":      # waited, then withdrew the approval request
                out.update({"status": "approval_timeout", "error": "Approval timed out, request withdrawn",
                            "decision": _decision_brief(d)})
            else:
                out.update({"status": "approval_pending", "error": "Waiting for human approval",
                            "decision": _decision_brief(d)})
            out["invocation_id"] = _invocation_of(events)
            return out
        except PriceExceeded as e:
            inv_id = _invocation_of(events)
            if inv_id and self.market.rail is not None:
                self.market.rail.release(inv_id)  # never shown to the guard: it must not count as an open order
            out.update({"status": "price_exceeded", "error": f"Price ${e.amount} exceeds the price cap ${e.limit}",
                        "invocation_id": inv_id})
            return out
        except PaymentUnconfirmed as e:
            out.update({"status": "payment_unconfirmed", "invocation_id": e.invocation_id,
                        "decision": _decision_brief(e.decision),
                        "error": f"{e} — the money may have moved. Do not pay again; collect the result later"})
            return out
        except PaymentFailed as e:
            out.update({"status": "payment_failed", "error": str(e), "decision": _decision_brief(e.decision),
                        "invocation_id": _invocation_of(events)})
            return out
        except GuardError as e:
            out.update({"status": "error", "error": _guard_message(e), "invocation_id": _invocation_of(events)})
            return out
        except Exception as e:  # noqa: BLE001 - anything else (a transport error the client did not map…)
            log.exception("paid call %s failed", agent_id)
            inv_id = _invocation_of(events)
            msg = str(e) or type(e).__name__
            if inv_id and any(ev.get("step") == "sign" and ev.get("status") == "done" for ev in events):
                # the wallet signed: the money may have moved. Never "failed", never paid again: collect it later
                out.update({"status": "payment_unconfirmed", "invocation_id": inv_id,
                            "error": f"{msg} — the money may have moved. Do not pay again; collect the result later"})
            else:
                out.update({"status": "error", "error": msg, "invocation_id": inv_id})
            return out
        finally:
            self.auth.drop_call_token(token)
        body = res.data if isinstance(res.data, dict) else {"raw": res.data}
        out["decision"] = _decision_brief(res.decision) if res.decision else None
        out["receipt"] = body.get("receipt") or res.receipt
        out["invocation_id"] = body.get("invocation_id") or res.invocation_id
        out["quote"] = body.get("quote")
        self._apply(out, res.status_code, body, paid=res.paid)
        return out

    @staticmethod
    def _apply(out: dict[str, Any], status_code: int, body: dict[str, Any], *, paid: bool) -> None:
        """Job fields from the market's answer (to the paid retry, or to the order when nothing was paid)."""
        if status_code == 200:
            out.update({"status": "succeeded", "result": body.get("result"), "duration_ms": body.get("duration_ms"),
                        "receipt": body.get("receipt") or out.get("receipt"), "error": None})
        elif status_code == 502 and body.get("error") == "agent_failed":
            out.update({"status": "agent_failed", "error": body.get("message"), "refund": body.get("refund")})
        elif not paid and status_code < 400:
            out.update({"status": "free", "result": body})
        elif not paid and body.get("error") in ORDER_ERRORS:
            out.update({"status": ORDER_ERRORS[body["error"]], "error": body.get("message") or body["error"],
                        "code": body.get("code"), "credit": body.get("credit")})
        else:
            detail = body.get("detail")
            out.update({"status": "error", "code": body.get("error"),
                        "error": body.get("message") or (detail if isinstance(detail, str) else None)
                        or body.get("error") or f"HTTP {status_code}", "refund": body.get("refund")})

    async def run(self, user: dict[str, Any], agent_id: str, input_: dict[str, Any], **kw: Any) -> dict[str, Any]:
        """``start`` and wait for the end: the answer is the finished job, with the ``id`` that ``collect`` takes.
        The run is shielded, so a client that hangs up does not cut a payment off half-way."""
        job = self.start(user, agent_id, input_, **kw)
        await asyncio.shield(self.jobs[job["id"]]["task"])
        return self.public(self.jobs[job["id"]])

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
                if self.jobs[k]["status"] != "running":
                    self.jobs.pop(k, None)
        return self.public(job)

    async def collect(self, cid: str, user: dict[str, Any]) -> dict[str, Any] | None:
        """Ask again for the result of a call whose payment was not confirmed in time (never pays again)."""
        job = self.jobs.get(cid)
        if not job or job["user_id"] != user["id"]:
            return None
        if job["status"] != "payment_unconfirmed" or not job.get("invocation_id") or self.market.rail is None:
            return self.public(job)
        status, body = await self.market.rail.redeem(user, job["invocation_id"])
        if status in (402, 502) and body.get("error") in ("payment_not_confirmed", "hsp_unreachable"):
            job["error"] = f"{body.get('message')} — the money may have moved. Do not pay again; collect the result later"
        else:
            self._apply(job, status, body, paid=True)
            job["receipt"] = body.get("receipt") or job.get("receipt")
            job["events"].append({"step": "result", "status": "done" if status < 400 else "failed",
                                  "title": "Result received" if status < 400 else f"Result failed ({status})",
                                  "at": iso_now(), "http_status": status, "invocation_id": job["invocation_id"]})
        job["collected_at"] = iso_now()
        return self.public(job)

    def get(self, cid: str, user_id: str) -> dict[str, Any] | None:
        job = self.jobs.get(cid)
        if not job or job["user_id"] != user_id:
            return None
        return self.public(job)

    @staticmethod
    def public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if k != "task"}


def _invocation_of(events: list[dict[str, Any]]) -> str | None:
    return next((e.get("invocation_id") for e in events if e.get("step") == "mandate"), None)


def _decision_brief(d: dict[str, Any] | None) -> dict[str, Any] | None:
    if not d:
        return None
    return {k: d.get(k) for k in ("decision_id", "result", "summary", "violations", "checks", "approval_id",
                                  "execution_status", "amount_usd", "merchant_name", "tx_hash", "flow_id", "signature",
                                  "mandate_hash", "signed_until", "pay_outcome", "explorer_url", "payment")}
