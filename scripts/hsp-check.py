#!/usr/bin/env python3
"""Live, read-only check of everything the market depends on at run time: HSP's MCP server, the payment chain and
the review chain.

    .venv/bin/python scripts/hsp-check.py                                   # configuration from the environment
    HSP_PROXY_URL=socks5h://127.0.0.1:1080 .venv/bin/python scripts/hsp-check.py --wallet 0x… --seller 0x…
    .venv/bin/python scripts/hsp-check.py --proxy socks5h://127.0.0.1:1080 --pay-to 0x… --attester 0x…
    .venv/bin/python scripts/hsp-check.py --json                            # machine-readable result
    .venv/bin/python scripts/hsp-check.py --create-order 0.01 --payer 0x…   # + one real, unpaid test order at HSP

What is checked, in order:
- the configuration in use (``hspkit.rail.RailConfig.from_env``; the flags override it);
- the egress IP the internet sees through the proxy: the IP HSP has to allow-list (best effort);
- HSP MCP: initialize, tools/list (the eight tools, equal to the recorded definitions), get_chain_config (it
  offers the configured token on the configured chain);
- the payment chain: the node's chain id, the token contract's DOMAIN_SEPARATOR() against the local token table,
  token and native balances of the pay-to address and of every --wallet;
- the review chain (HashKey Chain): the node, EAS, the deployed ReviewResolver (version, schema uid, schema
  registered, gate registered), the attester key (REVIEW_ATTESTER_KEY_FILE or --attester) and --seller's record.

Nothing is signed or sent. --create-order is the one exception to "read-only": it creates a real order at HSP
(nobody pays it; it expires), runs prepare_payment and the pre-signature checks on it, and asks before it does so
unless --yes is given. The proxy and node URLs are shown without credentials or paths; keys are never read except
to derive the attester's address. Exit code 0 only when no check failed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from hspkit.attestation import EAS_ADDRESS, REVIEW_NETWORKS, REVIEW_SCHEMA, SCHEMA_REGISTRY_ADDRESS, schema_uid
from hspkit.attester import RESOLVER_VERSION
from hspkit.auto_pay import ChainView
from hspkit.canonical import fmt_amount, from_units
from hspkit.chain import domain_separator, key_file_address
from hspkit.hsp_mcp import TOOLS, HspMcpClient, HspMcpError
from hspkit.hsp_mcp_checks import HSP_QA_TOOL_PINS, check_order, check_quote, check_tools
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.networks import Token, find_token
from hspkit.rail import RailConfig
from hspkit.util import now

ROOT = Path(__file__).resolve().parent.parent
EGRESS_IP_URL = "https://api.ipify.org?format=json"
NATIVE = {"sepolia": "ETH", "base-sepolia": "ETH", "arbitrum-sepolia": "ETH", "hashkey-testnet": "HSK",
          "hashkey": "HSK", "bsc-testnet": "tBNB"}
T = TypeVar("T")


# ---------------------------------------------------------------------- output
class Report:
    """Collects PASS / FAIL / SKIP lines; prints them as they come unless the output is JSON."""

    COLORS = {"PASS": "\033[32m", "FAIL": "\033[31m", "SKIP": "\033[33m"}

    def __init__(self, as_json: bool):
        self.as_json, self.items, self.section = as_json, [], ""
        self.color = sys.stdout.isatty() and not as_json

    def head(self, title: str) -> None:
        self.section = title
        if not self.as_json:
            print(f"\n\033[1m{title}\033[0m" if self.color else f"\n{title}")

    def note(self, text: str) -> None:
        if not self.as_json:
            print(f"        {text}")

    def add(self, status: str, name: str, detail: str = "") -> None:
        self.items.append({"section": self.section, "check": name, "status": status, "detail": detail})
        if not self.as_json:
            label = f"{self.COLORS[status]}{status}\033[0m" if self.color else status
            print(f"  {label}  {name}" + (f" — {detail}" if detail else ""))

    def check(self, ok: bool, name: str, detail: str = "") -> bool:
        self.add("PASS" if ok else "FAIL", name, detail)
        return ok

    def count(self, status: str) -> int:
        return sum(1 for i in self.items if i["status"] == status)


def show_url(url: str | None) -> str | None:
    """Scheme, host and port only: user names, passwords and API keys in a path or query stay hidden."""
    if not url:
        return None
    p = urlsplit(url)
    hidden = (p.path not in ("", "/")) or bool(p.query) or bool(p.username)
    port = f":{p.port}" if p.port else ""
    return f"{p.scheme}://{p.hostname or ''}{port}" + ("/…" if hidden else "")


class Scrubber:
    """Error texts can quote the URL they failed on; the secret parts of configured URLs are taken out."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def add(self, url: str | None) -> None:
        if url:
            self.urls.append(url)

    def __call__(self, e: BaseException | str) -> str:
        text = e if isinstance(e, str) else (f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
        for url in sorted(self.urls, key=len, reverse=True):
            text = text.replace(url, show_url(url) or "")
        return text[:300]


scrub = Scrubber()


async def within(seconds: float, aw: Awaitable[T]) -> T:
    """A dead tunnel or node must fail in seconds: every network step has a hard deadline."""
    return await asyncio.wait_for(aw, seconds)


# ---------------------------------------------------------------------- JSON-RPC
class Node:
    """Read-only JSON-RPC to one chain's node (mainnet too: this script never sends anything)."""

    def __init__(self, url: str, timeout: float):
        self.url, self.timeout, self._id = url, timeout, 0

    async def rpc(self, method: str, params: list[Any] | None = None) -> Any:
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or []}
        async with httpx.AsyncClient(timeout=self.timeout, headers={"User-Agent": "hsp-check"}) as http:
            r = await within(self.timeout + 2, http.post(self.url, json=body))
        if r.status_code >= 400:
            raise RuntimeError(f"{method}: HTTP {r.status_code}")
        out = r.json()
        if isinstance(out, dict) and out.get("error"):
            err = out["error"]
            raise RuntimeError(f"{method}: {err.get('message') if isinstance(err, dict) else err}")
        return out.get("result") if isinstance(out, dict) else None

    async def chain_id(self) -> int:
        return int(await self.rpc("eth_chainId"), 16)

    async def native(self, address: str) -> int:
        return int(await self.rpc("eth_getBalance", [address, "latest"]), 16)

    async def code(self, address: str) -> str:
        return str(await self.rpc("eth_getCode", [address, "latest"]) or "0x")

    async def call(self, to: str, signature: str, types: list[str], args: list[Any], out: list[str]) -> tuple:
        data = "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()
        raw = await self.rpc("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(raw, str) or len(raw) <= 2:
            raise RuntimeError(f"{signature}: empty answer (no contract at {to}?)")
        return decode(out, bytes.fromhex(raw[2:]))


def address_arg(value: str) -> str:
    try:
        return to_checksum_address(value)
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError(f"not an address: {value}") from None


def amount_arg(value: str) -> str:
    try:
        d = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not an amount: {value}") from None
    if not d.is_finite() or d <= 0 or d > 100:
        raise argparse.ArgumentTypeError("the test order amount must be more than 0 and at most 100 (USD)")
    return value


def native_text(wei: int, network: str) -> str:
    return f"{fmt_amount(from_units(wei, 18), max_places=6)} {NATIVE.get(network, 'native')}"


# ---------------------------------------------------------------------- sections
def configuration(r: Report, rail: RailConfig) -> dict[str, Any]:
    cfg = {"mcp_url": rail.mcp_url, "qa_server": rail.is_qa, "proxy": bool(rail.proxy),
           "proxy_url": show_url(rail.proxy), "merchant": rail.merchant, "pay_to": rail.pay_to,
           "network": rail.token.network, "chain_id": rail.token.chain_id, "coin": rail.token.coin,
           "token": rail.token.contract, "confirmation": rail.confirmation, "payment_rpc": show_url(rail.rpc_url)}
    r.head("Configuration")
    r.note(f"HSP MCP      {rail.mcp_url}" + ("  (QA server: tool definitions are pinned)" if rail.is_qa else ""))
    r.note(f"proxy        {show_url(rail.proxy) + ' (set)' if rail.proxy else 'none: direct connection'}")
    r.note(f"team name    {rail.merchant}")
    r.note(f"pay-to       {rail.pay_to or 'not set (HSP_MCP_PAY_TO / --pay-to)'}")
    r.note(f"token        {rail.token.coin} on {rail.token.network} (chain {rail.token.chain_id}) {rail.token.contract}")
    r.note(f"node         {show_url(rail.rpc_url) or 'none (PAYMENT_RPC_URL / --rpc)'}")
    r.note(f"confirmation {rail.confirmation}")
    return cfg


async def egress_ip(r: Report, rail: RailConfig, timeout: float, enabled: bool) -> str | None:
    r.head("Egress IP" + (" (through the proxy)" if rail.proxy else " (direct)"))
    if not enabled:
        r.add("SKIP", "egress IP", "--no-ip-lookup")
        return None
    try:
        async with httpx.AsyncClient(proxy=rail.proxy or None, timeout=timeout) as http:
            ip = (await within(timeout + 2, http.get(EGRESS_IP_URL))).json().get("ip")
    except Exception as e:  # noqa: BLE001  (best effort: the MCP check below says whether HSP admits us)
        r.add("SKIP", "egress IP", f"could not be determined ({scrub(e)})")
        return None
    if not isinstance(ip, str) or not ip:
        r.add("SKIP", "egress IP", "the IP echo service gave no address")
        return None
    r.add("PASS", "egress IP", f"{ip} — this is the address HSP must have on its allow list")
    return ip


def explain(e: Exception, rail: RailConfig) -> str:
    if isinstance(e, HspMcpError) and e.code == 403:
        return ("HTTP 403: this IP is not on HSP's allow list — is the tunnel up? "
                + ("(the proxy is set; check that it exits through the allow-listed IP)" if rail.proxy
                   else "(no proxy is set: HSP_PROXY_URL / --proxy)"))
    if isinstance(e, TimeoutError) or (isinstance(e, HspMcpError) and e.kind == "transport"):
        where = f"through the proxy {show_url(rail.proxy)} — is the tunnel up?" if rail.proxy \
            else "directly (no proxy set; HSP QA admits allow-listed IPs only)"
        return f"no answer {where} ({scrub(e)})"
    return scrub(e)


async def hsp_mcp(r: Report, rail: RailConfig, client: HspMcpClient, timeout: float) -> dict[str, Any] | None:
    """Returns get_chain_config's answer when HSP answered it (the test order needs it)."""
    r.head(f"HSP MCP ({rail.mcp_url})")
    names = ("tools/list", "tool definitions", "get_chain_config")
    try:
        server = await within(timeout * 2 + 2, client.connect())
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "initialize", explain(e, rail))
        for n in names:
            r.add("SKIP", n, "the server could not be reached")
        return None
    info = server.get("serverInfo") if isinstance(server, dict) else None
    r.add("PASS", "initialize", f"{(info or {}).get('name', '?')} {(info or {}).get('version', '')}".strip()
          + f" · protocol {server.get('protocolVersion') if isinstance(server, dict) else '?'}")

    try:
        tools = await within(timeout + 2, client.list_tools())
        got = {str(t.get("name")) for t in tools if isinstance(t, dict)}
        missing = [t for t in TOOLS if t not in got]
        r.check(not missing, "tools/list", f"all {len(TOOLS)} tools present" if not missing
                else f"missing: {', '.join(missing)}")
        if rail.is_qa:
            (pin,) = check_tools(tools, HSP_QA_TOOL_PINS)
            r.check(pin.ok, "tool definitions", pin.detail)
        else:
            r.add("SKIP", "tool definitions", "definitions are recorded for the QA server only")
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "tools/list", explain(e, rail))
        r.add("SKIP", "tool definitions", "no tool list")

    try:
        config = await within(timeout + 2, client.get_chain_config())
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "get_chain_config", explain(e, rail))
        return None
    tok = rail.token
    entry = next((t for t in config.get("tokens") or [] if isinstance(t, dict)
                  and str(t.get("chain_id")) in (str(tok.chain_id), hex(tok.chain_id))
                  and str(t.get("address", "")).lower() == tok.contract.lower()), None)
    if entry is None:
        r.add("FAIL", "get_chain_config", f"{tok.coin} {tok.contract} on chain {tok.chain_id} is not offered")
    else:
        same = (str(entry.get("decimals")) == str(tok.decimals) and entry.get("payment_protocol") == tok.protocol
                and bool(entry.get("is_stablecoin")) == tok.stable)
        r.check(same, "get_chain_config",
                f"offers {tok.coin} on {tok.network} ({tok.protocol}, {tok.decimals} decimals)" if same
                else f"offers {tok.coin} but with decimals {entry.get('decimals')}, {entry.get('payment_protocol')}, "
                     f"stablecoin {entry.get('is_stablecoin')} (local table: {tok.decimals}, {tok.protocol}, {tok.stable})")
    return config


async def payment_chain(r: Report, rail: RailConfig, wallets: list[str], timeout: float) -> None:
    tok = rail.token
    r.head(f"Payment chain: {tok.network} ({show_url(rail.rpc_url) or 'no node'})")
    addresses = ([("pay-to", rail.pay_to)] if rail.pay_to else []) + [("wallet", w) for w in wallets]
    if not rail.rpc_url:
        for n in ("node", "token domain", *(f"{label} {a}" for label, a in addresses)):
            r.add("SKIP", n, "no node configured (PAYMENT_RPC_URL / --rpc)")
        return
    scrub.add(rail.rpc_url)
    node = Node(rail.rpc_url, timeout)
    try:
        cid = await node.chain_id()
        head = int(await node.rpc("eth_blockNumber"), 16)
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "node", f"no answer ({scrub(e)})")
        for n in ("token domain", *(f"{label} {a}" for label, a in addresses)):
            r.add("SKIP", n, "the node does not answer")
        return
    if not r.check(cid == tok.chain_id, "node", f"chain id {cid}" + (f", head #{head:,}" if cid == tok.chain_id
                                                                      else f", expected {tok.chain_id}")):
        return
    try:
        if tok.protocol != "eip3009":
            r.add("SKIP", "token domain", f"{tok.coin} is paid with {tok.protocol}, not EIP-3009")
        else:
            (theirs,) = await node.call(tok.contract, "DOMAIN_SEPARATOR()", [], [], ["bytes32"])
            ours = domain_separator(tok)
            r.check("0x" + theirs.hex() == ours, "token domain",
                    f"DOMAIN_SEPARATOR() = local table (\"{tok.eip712_name}\" v{tok.eip712_version}) {ours[:18]}…"
                    if "0x" + theirs.hex() == ours else f"contract 0x{theirs.hex()[:16]}… ≠ local {ours[:18]}…")
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "token domain", scrub(e))
    if not rail.pay_to:
        r.add("SKIP", "pay-to balance", "no pay-to configured (HSP_MCP_PAY_TO / --pay-to)")
    for label, address in addresses:
        try:
            (raw,) = await node.call(tok.contract, "balanceOf(address)", ["address"], [address], ["uint256"])
            wei = await node.native(address)
        except Exception as e:  # noqa: BLE001
            r.add("FAIL", f"{label} {address}", scrub(e))
            continue
        gas = f"gas {native_text(wei, tok.network)}" if wei else f"no {NATIVE.get(tok.network, 'native')} for gas"
        r.add("PASS", f"{label} {address}", f"{fmt_amount(from_units(raw, tok.decimals))} {tok.coin} · {gas}")


def review_settings(network: str | None) -> tuple[str, Path, str]:
    """Resolved the way the market resolves them (agent_market.app.review_attester / scripts/review-attest.py)."""
    net = network or os.environ.get("REVIEW_ATTEST_NETWORK") or "hashkey-testnet"
    if net not in REVIEW_NETWORKS:
        raise SystemExit(f"unknown review network {net!r} (one of {', '.join(REVIEW_NETWORKS)})")
    path = Path(os.environ.get("REVIEW_DEPLOYMENT_FILE") or ROOT / "contracts" / "deployments" / f"{net}.json")
    return net, path, os.environ.get("REVIEW_ATTEST_RPC") or REVIEW_NETWORKS[net]["rpc"]


def attester_address(given: str | None) -> tuple[str | None, str, str | None]:
    """(address, where it came from, why it could not be read). The key file is read only to derive the address."""
    if given:
        return given, "--attester", None
    key_file = os.environ.get("REVIEW_ATTESTER_KEY_FILE")
    if not key_file:
        return None, "", None
    try:
        return key_file_address(Path(key_file).expanduser()), "REVIEW_ATTESTER_KEY_FILE", None
    except Exception as e:  # noqa: BLE001  (the message names the file, never the key)
        return None, "REVIEW_ATTESTER_KEY_FILE", scrub(e)


async def review_chain(r: Report, network: str | None, attester: tuple[str | None, str, str | None],
                       seller: str | None, timeout: float) -> None:
    net, path, rpc = review_settings(network)
    spec = REVIEW_NETWORKS[net]
    scrub.add(rpc)
    r.head(f"Review chain: {net} ({show_url(rpc)})")
    who, source, key_error = attester
    later = ["EAS", "resolver", "schema", "gate"] + (["attester"] if source else []) + (["seller"] if seller else [])
    node = Node(rpc, timeout)
    try:
        cid = await node.chain_id()
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "node", f"no answer ({scrub(e)})")
        for n in later:
            r.add("SKIP", n, "the node does not answer")
        return
    if not r.check(cid == spec["chain_id"], "node", f"chain id {cid}" + ("" if cid == spec["chain_id"]
                                                                        else f", expected {spec['chain_id']}")):
        return

    try:
        eas_code, reg_code = await node.code(EAS_ADDRESS), await node.code(SCHEMA_REGISTRY_ADDRESS)
        (registry,) = await node.call(EAS_ADDRESS, "getSchemaRegistry()", [], [], ["address"])
        ok = len(eas_code) > 2 and len(reg_code) > 2 and registry.lower() == SCHEMA_REGISTRY_ADDRESS.lower()
        r.check(ok, "EAS", f"EAS {EAS_ADDRESS} with SchemaRegistry {SCHEMA_REGISTRY_ADDRESS}" if ok
                else f"EAS code {len(eas_code) > 2}, registry code {len(reg_code) > 2}, registry {registry}")
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "EAS", scrub(e))

    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        resolver = to_checksum_address(record["resolver"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        r.add("FAIL", "resolver", f"no usable deployment record at {path} ({type(e).__name__})")
        for n in later[2:]:
            r.add("SKIP", n, "no deployment record")
        return
    r.note(f"deployment record {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    try:
        (version,) = await node.call(resolver, "version()", [], [], ["string"])
        (owner,) = await node.call(resolver, "owner()", [], [], ["address"])
        ok = version == RESOLVER_VERSION and record.get("resolver_version") == RESOLVER_VERSION
        r.check(ok, "resolver", f"ReviewResolver {resolver} version {version}, owner {to_checksum_address(owner)}"
                + ("" if ok else f" (expected {RESOLVER_VERSION}; record says {record.get('resolver_version')})"))
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "resolver", f"{resolver}: {scrub(e)}")

    try:
        uid = schema_uid(REVIEW_SCHEMA, resolver)
        (on_resolver,) = await node.call(resolver, "schemaUid()", [], [], ["bytes32"])
        (found,) = await node.call(SCHEMA_REGISTRY_ADDRESS, "getSchema(bytes32)", ["bytes32"], [bytes.fromhex(uid[2:])],
                                   ["(bytes32,address,bool,string)"])
        problems = [what for what, bad in (
            ("the record's schema text differs", record.get("schema") != REVIEW_SCHEMA),
            (f"the record says {record.get('schema_uid')}", str(record.get("schema_uid", "")).lower() != uid),
            (f"the resolver says 0x{on_resolver.hex()}", "0x" + on_resolver.hex() != uid),
            ("not registered in SchemaRegistry", "0x" + found[0].hex() != uid),
            ("registered with another resolver", found[0] != b"\0" * 32 and found[1].lower() != resolver.lower()),
        ) if bad]
        r.check(not problems, "schema", f"{uid} registered" if not problems else f"{uid}: " + "; ".join(problems))
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "schema", scrub(e))

    async def is_gate(address: str) -> bool:
        (flag,) = await node.call(resolver, "isGate(address)", ["address"], [to_checksum_address(address)], ["bool"])
        return bool(flag)

    try:
        gate = to_checksum_address(record["gate"])
        registered = await is_gate(gate)
        r.check(registered, "gate", f"{gate} (deployment record) "
                + ("is registered" if registered else "is NOT registered: the market's vouchers are refused"))
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "gate", scrub(e))

    if key_error:
        r.add("FAIL", "attester", f"{source}: {key_error}")
    elif who:
        try:
            registered, wei = await is_gate(who), await node.native(who)
            r.check(registered and wei > 0, "attester",
                    f"{who} ({source}): " + ("registered gate" if registered else "NOT a registered gate (set-gate)")
                    + (f", gas {native_text(wei, net)}" if wei else f", no {NATIVE.get(net, 'gas')} for gas"))
        except Exception as e:  # noqa: BLE001
            r.add("FAIL", "attester", scrub(e))
    else:
        r.add("SKIP", "attester", "neither REVIEW_ATTESTER_KEY_FILE nor --attester given")

    if seller:
        try:
            rec = await within(timeout * 3 + 2, ChainView(rpc, timeout=timeout).review_record(resolver, seller))
        except TimeoutError:
            rec = None
        if rec is None:
            r.add("FAIL", "seller", f"{seller}: the review record could not be read")
        else:
            count, avg = rec
            r.add("PASS", "seller", f"{seller}: {count} on-chain review(s)" + (f", average {avg:.2f}" if count else ""))


def confirm_order(amount: str, rail: RailConfig, payer: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Not creating the test order: this is not a terminal (use --yes)", file=sys.stderr)
        return False
    sys.stderr.write(f"\nCreate a real, unpaid test order at HSP: ${amount} {rail.token.coin} on {rail.token.network}, "
                     f"team '{rail.merchant}', pay-to {rail.pay_to}, payer {payer}.\n"
                     "Nothing is signed or paid; the order expires on its own. Type yes to go on: ")
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() == "yes"


async def test_order(r: Report, rail: RailConfig, client: HspMcpClient, config: dict[str, Any] | None, amount: str,
                     payer: str, assume_yes: bool, timeout: float) -> None:
    r.head("Test order (create_order → get_order → prepare_payment → pre-signature checks; never signed)")
    if config is None:
        r.add("SKIP", "test order", "HSP MCP did not answer get_chain_config")
        return
    if not confirm_order(amount, rail, payer, assume_yes):
        r.add("SKIP", "test order", "not confirmed")
        return
    stamp = int(time.time())
    cart = cart_mandate(order_id=f"hsp-check-{stamp}", payment_request_id=f"hsp-check-pr-{stamp}",
                        label="hsp-check test order (not paid)", amount_usd=amount, token=rail.token,
                        cart_expiry=now() + timedelta(minutes=15))
    try:
        created = await within(timeout * 2 + 2, client.create_order(rail.merchant, rail.pay_to or "", cart))
        flow_id = str(created.get("flow_id") or "")
        r.check(bool(flow_id), "create_order", f"flow {flow_id} {created.get('payment_url') or ''}".strip()
                if flow_id else f"no flow_id in the answer: {sorted(created)}")
        if not flow_id:
            return
        order = await within(timeout + 2, client.get_order(flow_id))
        r.add("PASS", "get_order", f"status {order.get('status')}")
        prepared = await within(timeout + 2, client.prepare_payment(flow_id, payer))
        r.add("PASS", "prepare_payment", f"quote until {prepared.get('quote_expires_at')}, "
              f"{prepared.get('token_total_raw')} raw units")
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "test order", explain(e, rail))
        return
    expected = rail.expected(payer=payer, amount_usd=amount)
    checks = check_order(expected, order, config) + check_quote(expected, order, prepared, config, now())
    failed = [c for c in checks if not c.ok]
    r.check(not failed, "pre-signature checks", f"{len(checks) - len(failed)} of {len(checks)} passed")
    for c in failed:
        r.add("FAIL", f"  {c.code}", f"[{c.severity}] {c.name}: {c.detail}")


# ---------------------------------------------------------------------- main
async def run(a: argparse.Namespace, rail: RailConfig, r: Report) -> dict[str, Any]:
    cfg = configuration(r, rail)
    scrub.add(rail.proxy)
    cfg["egress_ip"] = await egress_ip(r, rail, a.timeout, not a.no_ip_lookup)
    async with HspMcpClient(rail.mcp_url, proxy=rail.proxy or "", timeout=a.timeout, client_name="hsp-check") as client:
        config = await hsp_mcp(r, rail, client, a.timeout)
        await payment_chain(r, rail, a.wallet, a.timeout)
        await review_chain(r, a.review_network, a.attester_info, a.seller, a.timeout)
        if a.create_order:
            await test_order(r, rail, client, config, a.create_order, a.payer, a.yes, a.timeout)
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    ap.add_argument("--proxy", help="fixed-IP proxy, e.g. socks5h://127.0.0.1:1080 (default: HSP_PROXY_URL)")
    ap.add_argument("--merchant", help="team name HSP attributes payments to (default: HSP_MCP_MERCHANT)")
    ap.add_argument("--pay-to", type=address_arg, help="receiving address (default: HSP_MCP_PAY_TO)")
    ap.add_argument("--network", help="payment network (default: HSP_MCP_NETWORK or sepolia)")
    ap.add_argument("--coin", help="payment token (default: HSP_MCP_COIN or USDC)")
    ap.add_argument("--rpc", help="node of the payment chain (default: PAYMENT_RPC_URL or the network's public node)")
    ap.add_argument("--wallet", type=address_arg, action="append", default=[], metavar="ADDRESS",
                    help="also show this wallet's balances (repeatable)")
    ap.add_argument("--review-network", choices=sorted(REVIEW_NETWORKS),
                    help="review chain (default: REVIEW_ATTEST_NETWORK or hashkey-testnet)")
    ap.add_argument("--attester", type=address_arg, metavar="ADDRESS",
                    help="address that vouches for reviews (default: from REVIEW_ATTESTER_KEY_FILE)")
    ap.add_argument("--seller", type=address_arg, metavar="ADDRESS", help="show this seller's on-chain review record")
    ap.add_argument("--create-order", type=amount_arg, metavar="AMOUNT",
                    help="create a real, unpaid test order of AMOUNT USD at HSP and run the pre-signature checks")
    ap.add_argument("--payer", type=address_arg, metavar="ADDRESS", help="--create-order: the paying wallet")
    ap.add_argument("--yes", action="store_true", help="--create-order: do not ask")
    ap.add_argument("--no-ip-lookup", action="store_true", help=f"do not ask {EGRESS_IP_URL.split('?')[0]}")
    ap.add_argument("--timeout", type=float, default=10.0, help="seconds per network request (default 10)")
    ap.add_argument("--json", action="store_true", help="print one JSON document instead of lines")
    a = ap.parse_args()

    overrides: dict[str, Any] = {}
    if a.proxy is not None:
        overrides["proxy"] = a.proxy or None
    if a.merchant:
        overrides["merchant"] = a.merchant
    if a.pay_to:
        overrides["pay_to"] = a.pay_to
    if a.network or a.coin:
        network = a.network or os.environ.get("HSP_MCP_NETWORK") or "sepolia"
        coin = a.coin or os.environ.get("HSP_MCP_COIN") or "USDC"
        token: Token | None = find_token(network, coin)
        if token is None:
            ap.error(f"unsupported token {network}:{coin}")
        overrides["token"] = token
    if a.rpc:
        overrides["rpc_url"] = a.rpc
    try:
        rail = RailConfig.from_env(**overrides)
    except ValueError as e:
        ap.error(str(e))
    if a.create_order and not a.payer:
        ap.error("--create-order needs --payer ADDRESS (the wallet the quote is made for)")
    if a.create_order and not rail.pay_to:
        ap.error("--create-order needs a pay-to address (HSP_MCP_PAY_TO / --pay-to)")

    r = Report(a.json)
    a.attester_info = attester_address(a.attester)  # before the event loop: it reads a file
    cfg = asyncio.run(run(a, rail, r))
    passed, failed, skipped = r.count("PASS"), r.count("FAIL"), r.count("SKIP")
    if a.json:
        print(json.dumps({"ok": failed == 0, "config": cfg, "checks": r.items,
                          "summary": {"pass": passed, "fail": failed, "skip": skipped}}, indent=1))
    else:
        print(f"\nSummary: {passed} passed, {failed} failed, {skipped} skipped — "
              + ("everything checked is ready" if not failed else "see the FAIL lines above"))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
