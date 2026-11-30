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
STATE_KO = {
    "blocked": "Cloudflare가 이 IP를 차단 (허용목록에 없음)",
    "unauthorized": "HSP 앱 계층 도달 — IP 허용됨, 인증 필요",
    "forbidden": "HSP 앱 계층 도달 — 앱 키가 없거나 권한 없음",
    "reachable": "HSP 앱 계층 도달 — IP 허용됨",
    "authenticated": "HMAC 인증 통과",
    "unexpected": "예상하지 못한 응답",
    "unreachable": "연결 실패",
}


def show_probe(r: dict[str, Any], creds: bool) -> None:
    print(f"  · upstream {r['upstream']}" + (f" · proxy {r['proxy']}" if r.get("proxy") else " · 프록시 없음 (직접)"))
    if r.get("egress_ip"):
        print(f"  {OK} HSP가 보게 될 출구 IP: \033[1m{r['egress_ip']}\033[0m")
    elif r.get("egress_ip_error"):
        print(f"  {WARN} 출구 IP 조회 실패: {r['egress_ip_error']}")
    u = r["unauthenticated"]
    mark = BAD if u["state"] in ("blocked", "unreachable", "unexpected") else OK
    extra = f" (cf-ray {u['cf_ray']})" if u.get("cf_ray") else f" (HTTP {u.get('http')} code {u.get('code')})" \
        if u.get("http") else f" ({u.get('detail')})"
    print(f"  {mark} 인증 없는 요청 → {STATE_KO.get(u['state'], u['state'])}{extra}")
    if creds:
        a = r.get("authenticated")
        if not a:
            print(f"  {WARN} 자격증명 확인 생략 (IP가 먼저 허용되어야 함)")
        else:
            mark = OK if a["state"] == "authenticated" else BAD
            print(f"  {mark} 서명 요청 → {STATE_KO.get(a['state'], a['state'])} (HTTP {a.get('http')} code {a.get('code')}"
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
        print(f"  {BAD} RPC 접속 실패: {e}")
        return False
    print(f"  {OK if cid == spec['chain_id'] else BAD} chain id {cid} · head #{head:,}")
    path = relayer_key_file()
    if path.exists():
        addr = json.loads(path.read_text()).get("address", "")
        gas = int(call("eth_getBalance", addr, "latest"), 16)
        print(f"  {OK if gas >= 10**15 else WARN} relayer {addr} 가스 {gas / 1e18:.6f} {spec['native']}"
              + ("" if gas >= 10**15 else f" — {spec['faucet_url']} 에서 받기"))
    else:
        print(f"  {WARN} relayer 키 없음 — scripts/hsk-chain-check.py 로 만들고 주소를 확인")
    return cid == spec["chain_id"]


async def create_order(base: str, proxy: str | None, creds: tuple[str, str], key_pem: str, pay_to: str) -> bool:
    """Create a 0.01 USDC test order on HSP and look at its flow the way the bridge does. Nobody pays it."""
    from hspkit.merchant import HspError, HspMerchantClient, MerchantConfig

    name = os.environ.get("HSP_MERCHANT_NAME", "Agent Market")
    transport = httpx.AsyncHTTPTransport(proxy=proxy) if proxy else None
    m = HspMerchantClient(MerchantConfig(base, creds[0], creds[1], name, key_pem, pay_to,
                                         [find_token("hashkey-testnet", "USDC")]), transport=transport)
    cid = f"LIVECHECK-{int(time.time())}"
    try:
        contents = m.build_cart_contents(cart_id=cid, payment_request_id=f"PR-{cid}", expires_in=900,
                                         items=[{"label": "live check", "amount": "0.01"}])
        order = await m.create_order(contents)
        print(f"  {OK} 주문 생성 (HMAC + ES256K JWT 통과) · flow {order['flow_id']} · {order.get('payment_url')}")
        async with httpx.AsyncClient(proxy=proxy or None, timeout=20) as c:
            r = await c.get(f"{base}/api/v1/payment/flow/{order['flow_id']}")
        try:
            body = r.json()
        except ValueError:
            body = {}
        data = body.get("data") if isinstance(body, dict) else None
        cm = data.get("cart_mandate") if isinstance(data, dict) else None
        if isinstance(cm, dict) and isinstance(cm.get("contents"), dict):
            print(f"  {OK} 결제자용 flow 조회: Cart Mandate 포함 → 브리지가 HSP 문서를 그대로 사용")
        else:
            keys = sorted(data) if isinstance(data, dict) else []
            print(f"  {WARN} 결제자용 flow 조회: HTTP {r.status_code}, 필드 {keys[:12]} → 브리지가 주문 기록과 "
                  "조회 API로 문서를 재구성")
        try:
            p = await m.get_payment(flow_id=order["flow_id"])
            print(f"  {OK} 결제 조회 API: {p.get('status') if isinstance(p, dict) else p}")
        except HspError as e:
            print(f"  {OK if e.code == 10003 else WARN} 결제 조회 API: code {e.code} {e.msg} (아직 결제 없음)")
        return True
    except HspError as e:
        print(f"  {BAD} 주문 생성 실패: code {e.code} {e.msg}")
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

    print(f"\n\033[1m■ HSP 접근 ({base})\033[0m  자격증명: "
          + (f"app key {key[:4]}…" if creds else "없음 (HSP_APP_KEY / HSP_APP_SECRET)"))
    r = asyncio.run(probe_access(base, proxy=args.proxy, credentials=creds,
                                 egress_url=None if args.no_ip_lookup else EGRESS_IP_URL))
    show_probe(r, bool(creds))
    ok = bool(r["ok"])

    if args.gateway:
        print(f"\n\033[1m■ 실행 중인 브리지 {args.gateway}\033[0m (브리지 서버의 출구 기준)")
        try:
            g = httpx.get(f"{args.gateway.rstrip('/')}/sandbox/upstream/check", timeout=40)
            if g.status_code == 404:
                print(f"  {WARN} 브리지 모드가 아닙니다: 게이트웨이를 HSP_UPSTREAM_URL 과 함께 실행하세요")
            else:
                show_probe(g.json(), bool(g.json().get("authenticated")) or bool(creds))
                ok = ok and bool(g.json().get("ok"))
        except (httpx.HTTPError, ValueError) as e:
            print(f"  {BAD} 브리지에 연결할 수 없습니다: {e}")
            ok = False

    if args.create_order:
        print("\n\033[1m■ 테스트 주문 (HSP에 0.01 USDC 주문 생성, 결제는 하지 않음)\033[0m")
        key_path = os.environ.get("HSP_MERCHANT_PRIVATE_KEY_PATH") or ""
        if not (creds and r["reachable"]):
            print(f"  {WARN} 생략: IP 허용과 자격증명이 먼저 필요합니다")
        elif not os.path.exists(key_path):
            print(f"  {BAD} HSP_MERCHANT_PRIVATE_KEY_PATH (온보딩 때 공개키를 등록한 ES256K 개인키) 가 필요합니다")
            ok = False
        else:
            pay_to = os.environ.get("HSP_PAY_TO") or json.loads(relayer_key_file().read_text())["address"]
            with open(key_path, encoding="utf-8") as f:
                key_pem = f.read()
            ok = asyncio.run(create_order(base, args.proxy, creds, key_pem, pay_to)) and ok

    ok = chain_check(args.network) and ok

    state = r["unauthenticated"]["state"]
    print("\n다음 단계:")
    if state == "blocked":
        ip = r.get("egress_ip") or "(출구 IP)"
        print(f"  1. HashKey에 출구 IP {ip} 의 허용을 요청합니다. 가정·사무실 회선의 유동 IP는 바뀔 수 있으니")
        print("     고정 IP가 있는 서버(클라우드 VM 등)에서 게이트웨이를 실행하거나, 그 서버의 프록시를 HSP_PROXY_URL 로 지정합니다.")
        print("  2. 허용 후 이 스크립트를 다시 실행해 'HSP 앱 계층 도달'을 확인합니다.")
    elif not creds:
        print("  1. HashKey 가맹점 온보딩으로 app_key / app_secret 을 받아 HSP_APP_KEY / HSP_APP_SECRET 에 넣습니다.")
    elif r.get("authenticated", {}).get("state") != "authenticated":
        print("  1. 자격증명이 거부되었습니다. app_key / app_secret 과 서버 시계(±300초)를 확인합니다.")
    else:
        print("  1. 게이트웨이를 브리지로 실행합니다: CHAIN_MODE=hashkey-testnet HSP_UPSTREAM_URL=qa (+ HSP_PROXY_URL)")
        print("  2. Agent Market 을 HSP_MODE=live 로 실행합니다 (HSP_GATEWAY_URL 은 브리지 주소).")
        if not args.create_order:
            print("  3. --create-order 로 실제 주문과 결제자용 flow 형식을 확인합니다.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
