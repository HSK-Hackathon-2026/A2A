#!/usr/bin/env python3
"""Live HSP access check: can this host (or the fixed-IP egress) reach HashKey's HSP, and is HashKey Chain reachable?

    .venv/bin/python scripts/hsp-live-check.py                        # this host → HSP QA (read-only)
    .venv/bin/python scripts/hsp-live-check.py --proxy http://user:pw@203.0.113.10:3128   # through the egress proxy
    .venv/bin/python scripts/hsp-live-check.py --gateway http://localhost:4000            # as the running bridge sees it
    HSP_APP_KEY=… HSP_APP_SECRET=… .venv/bin/python scripts/hsp-live-check.py           # + HMAC authentication
    … --create-order                       # + create a 0.01 USDC test order on HSP and inspect its flow (no funds move)

HashKey's QA/production gateways admit allow-listed source IPs only. The check reports the egress IP that HSP sees, so
that is the IP to register. Without --create-order it sends read-only requests only: an IP echo (api.ipify.org, skip
with --no-ip-lookup), one GET /api/v1/merchant/payments with a random id, and JSON-RPC reads on HashKey Chain.
Credentials and proxy passwords are never printed. Exit code 0: HSP reachable (and authenticated, with credentials).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

import httpx
from hsp_gateway.onchain import CHAINS, relayer_key_file
from hsp_gateway.upstream import EGRESS_IP_URL, ENVIRONMENTS, probe_access, resolve_upstream
from hspkit.networks import find_token

OK, BAD, WARN = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m!\033[0m"
STATE_TEXT = {
    "blocked": "Cloudflare blocks this IP (not on the allow list)",
    "unauthorized": "HSP app layer reached — IP allowed, authentication required",
    "forbidden": "HSP app layer reached — app key missing or not permitted",
    "reachable": "HSP app layer reached — IP allowed",
    "authenticated": "HMAC authentication passed",
    "unexpected": "Unexpected response",
    "unreachable": "Connection failed",
}


def show_probe(r: dict[str, Any], creds: bool) -> None:
    print(f"  · upstream {r['upstream']}" + (f" · proxy {r['proxy']}" if r.get("proxy") else " · no proxy (direct)"))
    if r.get("egress_ip"):
        print(f"  {OK} Egress IP that HSP will see: \033[1m{r['egress_ip']}\033[0m")
    elif r.get("egress_ip_error"):
        print(f"  {WARN} Egress IP lookup failed: {r['egress_ip_error']}")
    u = r["unauthenticated"]
    mark = BAD if u["state"] in ("blocked", "unreachable", "unexpected") else OK
    extra = f" (cf-ray {u['cf_ray']})" if u.get("cf_ray") else f" (HTTP {u.get('http')} code {u.get('code')})" \
        if u.get("http") else f" ({u.get('detail')})"
    print(f"  {mark} Unauthenticated request → {STATE_TEXT.get(u['state'], u['state'])}{extra}")
    if creds:
        a = r.get("authenticated")
        if not a:
            print(f"  {WARN} Credential check skipped (the IP must be allowed first)")
        else:
            mark = OK if a["state"] == "authenticated" else BAD
            print(f"  {mark} Signed request → {STATE_TEXT.get(a['state'], a['state'])} (HTTP {a.get('http')} code {a.get('code')}"
                  f" {a.get('msg') or ''})")


def chain_check(network: str) -> bool:
    spec = CHAINS[network]
    rpc = os.environ.get("HSK_RPC_URL") or spec["rpc_url"]
    print(f"\n\033[1m■ {spec['label']}\033[0m  RPC {rpc}")

    def call(method: str, *params: Any) -> Any:
        r = httpx.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)},
                       timeout=15).json()
        if "error" in r:
            raise RuntimeError(r["error"])
        return r["result"]

    try:
        cid, head = int(call("eth_chainId"), 16), int(call("eth_blockNumber"), 16)
    except (httpx.HTTPError, RuntimeError, ValueError) as e:
        print(f"  {BAD} RPC connection failed: {e}")
        return False
    print(f"  {OK if cid == spec['chain_id'] else BAD} chain id {cid} · head #{head:,}")
    path = relayer_key_file()
    if path.exists():
        addr = json.loads(path.read_text()).get("address", "")
        gas = int(call("eth_getBalance", addr, "latest"), 16)
        print(f"  {OK if gas >= 10**15 else WARN} relayer {addr} gas {gas / 1e18:.6f} {spec['native']}"
              + ("" if gas >= 10**15 else f" — get some at {spec['faucet_url']}"))
    else:
        print(f"  {WARN} No relayer key — create it with scripts/hsk-chain-check.py and check its address")
    return cid == spec["chain_id"]


async def create_order(base: str, proxy: str | None, creds: tuple[str, str], key_pem: str, pay_to: str) -> bool:
    """Create a 0.01 USDC test order on HSP and look at its flow the way the bridge does. Nobody pays it."""
    from hspkit.merchant import HspError, HspMerchantClient, MerchantConfig

    name = os.environ.get("HSP_MERCHANT_NAME", "AgentPort")
    transport = httpx.AsyncHTTPTransport(proxy=proxy) if proxy else None
    m = HspMerchantClient(MerchantConfig(base, creds[0], creds[1], name, key_pem, pay_to,
                                         [find_token("hashkey-testnet", "USDC")]), transport=transport)
    cid = f"LIVECHECK-{int(time.time())}"
    try:
        contents = m.build_cart_contents(cart_id=cid, payment_request_id=f"PR-{cid}", expires_in=900,
                                         items=[{"label": "live check", "amount": "0.01"}])
        order = await m.create_order(contents)
        print(f"  {OK} Order created (HMAC + ES256K JWT accepted) · flow {order['flow_id']} · {order.get('payment_url')}")
        async with httpx.AsyncClient(proxy=proxy or None, timeout=20) as c:
            r = await c.get(f"{base}/api/v1/payment/flow/{order['flow_id']}")
        try:
            body = r.json()
        except ValueError:
            body = {}
        data = body.get("data") if isinstance(body, dict) else None
        cm = data.get("cart_mandate") if isinstance(data, dict) else None
        if isinstance(cm, dict) and isinstance(cm.get("contents"), dict):
            print(f"  {OK} Payer flow lookup: includes the Cart Mandate → the bridge uses HSP's document as is")
        else:
            keys = sorted(data) if isinstance(data, dict) else []
            print(f"  {WARN} Payer flow lookup: HTTP {r.status_code}, fields {keys[:12]} → the bridge rebuilds the document "
                  "from the order record and the payment query API")
        try:
            p = await m.get_payment(flow_id=order["flow_id"])
            print(f"  {OK} Payment query API: {p.get('status') if isinstance(p, dict) else p}")
        except HspError as e:
            print(f"  {OK if e.code == 10003 else WARN} Payment query API: code {e.code} {e.msg} (no payment yet)")
        return True
    except HspError as e:
        print(f"  {BAD} Order creation failed: code {e.code} {e.msg}")
        return False
    finally:
        await m.aclose()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--upstream", default=os.environ.get("HSP_UPSTREAM_URL") or "qa",
                    help=f"qa | stg | prod | URL (default: HSP_UPSTREAM_URL or qa = {ENVIRONMENTS['qa']})")
    ap.add_argument("--proxy", default=os.environ.get("HSP_PROXY_URL"), help="fixed-IP egress proxy (HSP_PROXY_URL)")
    ap.add_argument("--gateway", default=None, help="running live bridge to check from its host (optional)")
    ap.add_argument("--network", default="hashkey-testnet", choices=sorted(CHAINS))
    ap.add_argument("--no-ip-lookup", action="store_true", help=f"do not ask {EGRESS_IP_URL} for the egress IP")
    ap.add_argument("--create-order", action="store_true", help="create a 0.01 USDC test order on HSP (no funds move)")
    args = ap.parse_args()
    base = resolve_upstream(args.upstream)
    key, secret = os.environ.get("HSP_APP_KEY"), os.environ.get("HSP_APP_SECRET")
    creds = (key, secret) if key and secret else None

    print(f"\n\033[1m■ HSP access ({base})\033[0m  credentials: "
          + (f"app key {key[:4]}…" if creds else "none (HSP_APP_KEY / HSP_APP_SECRET)"))
    r = asyncio.run(probe_access(base, proxy=args.proxy, credentials=creds,
                                 egress_url=None if args.no_ip_lookup else EGRESS_IP_URL))
    show_probe(r, bool(creds))
    ok = bool(r["ok"])

    if args.gateway:
        print(f"\n\033[1m■ Running bridge {args.gateway}\033[0m (as seen from the bridge server's egress)")
        try:
            g = httpx.get(f"{args.gateway.rstrip('/')}/sandbox/upstream/check", timeout=40)
            if g.status_code == 404:
                print(f"  {WARN} Not in bridge mode: run the gateway with HSP_UPSTREAM_URL")
            else:
                show_probe(g.json(), bool(g.json().get("authenticated")) or bool(creds))
                ok = ok and bool(g.json().get("ok"))
        except (httpx.HTTPError, ValueError) as e:
            print(f"  {BAD} Cannot reach the bridge: {e}")
            ok = False

    if args.create_order:
        print("\n\033[1m■ Test order (creates a 0.01 USDC order on HSP, never paid)\033[0m")
        key_path = os.environ.get("HSP_MERCHANT_PRIVATE_KEY_PATH") or ""
        if not (creds and r["reachable"]):
            print(f"  {WARN} Skipped: the IP must be allowed and credentials set first")
        elif not os.path.exists(key_path):
            print(f"  {BAD} HSP_MERCHANT_PRIVATE_KEY_PATH is required (the ES256K private key whose public key was "
                  "registered at onboarding)")
            ok = False
        else:
            pay_to = os.environ.get("HSP_PAY_TO") or json.loads(relayer_key_file().read_text())["address"]
            with open(key_path, encoding="utf-8") as f:
                key_pem = f.read()
            ok = asyncio.run(create_order(base, args.proxy, creds, key_pem, pay_to)) and ok

    ok = chain_check(args.network) and ok

    state = r["unauthenticated"]["state"]
    print("\nNext steps:")
    if state == "blocked":
        ip = r.get("egress_ip") or "(egress IP)"
        print(f"  1. Ask HashKey to allow-list the egress IP {ip}. Dynamic IPs on home or office lines can change, so")
        print("     run the gateway on a server with a fixed IP (a cloud VM, for example) or set that server's proxy as HSP_PROXY_URL.")
        print("  2. Once it is allowed, run this script again and look for 'HSP app layer reached'.")
    elif not creds:
        print("  1. Get an app_key / app_secret through HashKey merchant onboarding and set HSP_APP_KEY / HSP_APP_SECRET.")
    elif r.get("authenticated", {}).get("state") != "authenticated":
        print("  1. The credentials were rejected. Check the app_key / app_secret and the server clock (±300 s).")
    else:
        print("  1. Run the gateway as a bridge: CHAIN_MODE=hashkey-testnet HSP_UPSTREAM_URL=qa (+ HSP_PROXY_URL)")
        print("  2. Run AgentPort with HSP_MODE=live (HSP_GATEWAY_URL = the bridge URL).")
        if not args.create_order:
            print("  3. Use --create-order to check a real order and the payer flow format.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
