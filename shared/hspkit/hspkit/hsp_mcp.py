"""HSP Agentic Payment MCP client — the hackathon's official payment path.

The server (QA: https://mcp-qa.hashkeymerchant.com/) speaks MCP Streamable HTTP and exposes eight tools. It needs
no merchant credentials, only an allow-listed egress IP, so ``proxy`` takes the fixed-IP proxy (``HSP_PROXY_URL``,
e.g. ``socks5h://127.0.0.1:1080``).

This client only calls the server's tools. It never assembles the x402 payload, computes payment_hash or builds
the user_authorization JWT: prepare_payment and finalize_payment do that on the server.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

MCP_QA_URL = "https://mcp-qa.hashkeymerchant.com/"
PROTOCOL_VERSION = "2025-06-18"
TOOLS = ("get_chain_config", "create_order", "get_order", "prepare_payment", "finalize_payment", "estimate_fee",
         "submit_payment", "query_payment")
QUOTE_EXPIRED = 30043  # quote older than 5 minutes, or network / asset / payTo differ from the order
# The QA gateway's answer to get_order and query_payment once an order's time (its cart_expiry) is over, for paid and
# unpaid orders alike and whichever id is asked with: "gateway code 10003: payment timeout" (seen 2026-12-02)
PAYMENT_TIMEOUT = 10003


class HspMcpError(Exception):
    """``kind`` tells who failed: ``transport`` (no answer), ``http``, ``rpc``, ``protocol`` (unreadable answer)
    or ``tool`` (the server answered and refused). Only ``tool`` means the request was definitely not carried out."""

    def __init__(self, message: str, *, code: int | None = None, tool: str | None = None, detail: Any = None,
                 kind: str = "protocol"):
        super().__init__(message)
        self.code, self.tool, self.detail, self.kind = code, tool, detail, kind

    @property
    def quote_expired(self) -> bool:
        return self.code == QUOTE_EXPIRED


def _error_code(text: str) -> int | None:
    try:
        j = json.loads(text)
        if isinstance(j, dict) and isinstance(j.get("code"), int):
            return j["code"]
    except ValueError:
        pass
    # only a number the server calls a code: a bare 30043 can be a duration or an amount, and reading it as
    # "quote expired" would report a payment the server may have taken as one it refused
    found = set(re.findall(r"""(?<![A-Za-z])code["'\s:=]{0,4}([1-9][0-9]{3,5})(?![0-9.])""", text, re.I | re.A))
    return int(found.pop()) if len(found) == 1 else None


def _message_for(response: httpx.Response, rpc_id: int) -> dict[str, Any]:
    """The JSON-RPC message answering ``rpc_id`` (the server replies as SSE or as plain JSON)."""
    found: dict[str, Any] | None = None
    if "text/event-stream" in response.headers.get("content-type", ""):
        # one SSE event = the lines up to a blank line; several data lines join with "\n"
        for event in response.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].removeprefix(" ") for line in event.split("\n") if line.startswith("data:"))
            try:
                msg = json.loads(data) if data else None
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == rpc_id:
                found = msg
    else:
        try:
            msg = response.json()
        except ValueError:
            msg = None
        if isinstance(msg, dict) and msg.get("id") == rpc_id:
            found = msg
    if found is None:
        raise HspMcpError("The HSP MCP response has no result", detail=response.text[:300])
    return found


class HspMcpClient:
    def __init__(self, url: str | None = None, *, proxy: str | None = None, transport: Any = None,
                 timeout: float = 30.0, client_name: str = "hspkit"):
        self.url = url or os.environ.get("HSP_MCP_URL") or MCP_QA_URL
        self.proxy = proxy if proxy is not None else os.environ.get("HSP_PROXY_URL")
        self.client_name = client_name
        self.server: dict[str, Any] | None = None
        self._transport, self._timeout = transport, timeout
        self._http: httpx.AsyncClient | None = None
        self._session: str | None = None
        self._id = 0

    async def __aenter__(self) -> HspMcpClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            if self._transport is not None:
                self._http = httpx.AsyncClient(transport=self._transport, timeout=self._timeout)
            else:
                self._http = httpx.AsyncClient(proxy=self.proxy or None, timeout=self._timeout)
        return self._http

    async def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False,
                   reconnect: bool = True) -> Any:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            self._id += 1
            body["id"] = self._id
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        try:
            r = await self._client().post(self.url, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise HspMcpError(f"Could not reach HSP MCP: {e!r}", kind="transport") from e
        if r.status_code == 404 and self._session and method != "initialize" and reconnect:
            # the session expired: start a new one and send the same request once more
            self._session, self.server = None, None
            await self.connect()
            return await self._rpc(method, params, notify=notify, reconnect=False)
        if r.status_code == 403:
            raise HspMcpError("HSP MCP refused this source IP. Check the allow list and HSP_PROXY_URL",
                              code=403, kind="http")
        if r.status_code >= 400:
            raise HspMcpError(f"HSP MCP HTTP {r.status_code}: {r.text[:200]}", code=r.status_code, kind="http")
        if r.headers.get("mcp-session-id"):
            self._session = r.headers["mcp-session-id"]
        if notify:
            return None
        msg = _message_for(r, body["id"])
        if msg.get("error"):
            err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
            code = err.get("code") if isinstance(err.get("code"), int) else None
            raise HspMcpError(str(err.get("message", "rpc error")), code=code, detail=err, kind="rpc")
        return msg.get("result")

    async def connect(self) -> dict[str, Any]:
        if self.server is None:
            self.server = await self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": "0.1"}})
            await self._rpc("notifications/initialized", notify=True)
        return self.server

    async def list_tools(self) -> list[dict[str, Any]]:
        await self.connect()
        res = await self._rpc("tools/list")
        tools = res.get("tools") if isinstance(res, dict) else None
        if not isinstance(tools, list):
            raise HspMcpError("tools/list: the response could not be read", detail=str(res)[:300])
        return tools

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        await self.connect()
        res = await self._rpc("tools/call", {"name": tool, "arguments": arguments or {}})
        if not isinstance(res, dict):
            raise HspMcpError(f"{tool}: the response could not be read", tool=tool, detail=str(res)[:300])
        parts = res.get("content") if isinstance(res.get("content"), list) else []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("type") == "text")
        if res.get("isError"):
            raise HspMcpError(text or f"{tool} failed", code=_error_code(text), tool=tool, detail=res, kind="tool")
        if isinstance(res.get("structuredContent"), dict):
            return res["structuredContent"]
        try:
            out = json.loads(text)
        except ValueError:
            raise HspMcpError(f"{tool}: the response could not be read", tool=tool, detail=text[:300]) from None
        return out if isinstance(out, dict) else {"data": out}

    # ------------------------------------------------------------------ the eight tools
    async def get_chain_config(self) -> dict[str, Any]:
        return await self.call("get_chain_config")

    async def create_order(self, merchant_name: str, pay_to: str, cart_mandate: dict[str, Any],
                           redirect_url: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"merchant_name": merchant_name, "pay_to": pay_to, "cart_mandate": cart_mandate}
        if redirect_url:
            args["redirect_url"] = redirect_url
        return await self.call("create_order", args)

    async def get_order(self, flow_id: str) -> dict[str, Any]:
        return await self.call("get_order", {"flow_id": flow_id})

    async def estimate_fee(self, payment_request_id: str, payment_payload: str, merchant_name: str) -> dict[str, Any]:
        return await self.call("estimate_fee", {"payment_request_id": payment_request_id,
                                                "payment_payload": payment_payload, "merchant_name": merchant_name})

    async def prepare_payment(self, flow_id: str, payer: str, protocol: str = "eip3009") -> dict[str, Any]:
        return await self.call("prepare_payment", {"flow_id": flow_id, "payer": payer, "protocol": protocol})

    async def finalize_payment(self, signature: str, prepared: dict[str, Any]) -> dict[str, Any]:
        """``prepared`` is prepare_payment's result; its payload, contents and cart_hash go back unchanged."""
        return await self.call("finalize_payment", {
            "signature": signature, "payment_payload": prepared["payment_payload"],
            "payment_mandate_contents": prepared["payment_mandate_contents"], "cart_hash": prepared["cart_hash"]})

    async def submit_payment(self, payment_mandate_json: str) -> dict[str, Any]:
        return await self.call("submit_payment", {"payment_mandate_json": payment_mandate_json})

    async def query_payment(self, expected_merchant_name: str, *, flow_id: str | None = None,
                            payment_request_id: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"expected_merchant_name": expected_merchant_name}
        if flow_id:
            args["flow_id"] = flow_id
        if payment_request_id:
            args["payment_request_id"] = payment_request_id
        return await self.call("query_payment", args)
