#!/usr/bin/env python3
"""구매 에이전트 쪽 흐름: 마켓의 판매 에이전트를 HSP MCP 결제로 사서 쓰고 리뷰한다.

    # 1) 주문: 마켓이 가격 상한을 확인하고 HSP 주문을 만든다. 결제 명령을 알려 준다
    .venv/bin/python scripts/a2a-buy.py order --agent permit-audit --payer 0x<결제 지갑> --input '{"items": [...]}'
    # 2) 결제: 알려 준 명령(scripts/hsp-mcp-pay.py --flow …)을 직접 실행한다. 서명 전 대조를 거친다
    # 3) 결과 받기: HSP 가 그 주문의 결제를 확인해 준 뒤에만 판매 에이전트가 실행된다
    .venv/bin/python scripts/a2a-buy.py redeem --invocation inv_…
    # 4) 리뷰: 결제한 지갑의 리뷰로 기록되고, 체인 기록은 그 결제 거래를 가리킨다
    .venv/bin/python scripts/a2a-buy.py review --invocation inv_… --score 5 --reason "…"

이 스크립트는 키를 다루지 않는다. 마켓 계정으로 로그인만 한다(비밀번호는 MARKET_PASSWORD 환경변수 또는 입력).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

import httpx

OK, BAD = "\033[32m✔\033[0m", "\033[31m✖\033[0m"


def login(base: str, user: str) -> httpx.Client:
    password = os.environ.get("MARKET_PASSWORD") or getpass.getpass(f"{user} 의 마켓 비밀번호: ")
    c = httpx.Client(base_url=base, timeout=120)
    r = c.post("/api/v1/auth/login", json={"username": user, "password": password})
    if r.status_code != 200:
        sys.exit(f"{BAD} 로그인하지 못했습니다 (HTTP {r.status_code})")
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return c


def show(title: str, body: dict) -> None:
    print(f"{title}\n{json.dumps(body, ensure_ascii=False, indent=2)}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["order", "redeem", "review"])
    ap.add_argument("--market", default=os.environ.get("MARKET_URL", "http://127.0.0.1:4100"))
    ap.add_argument("--user", default=os.environ.get("MARKET_USER", "demo"))
    ap.add_argument("--agent", help="판매 에이전트 id")
    ap.add_argument("--input", default="{}", help="에이전트 입력(JSON)")
    ap.add_argument("--payer", help="결제할 지갑 주소")
    ap.add_argument("--invocation", help="주문 때 받은 invocation_id")
    ap.add_argument("--score", type=int)
    ap.add_argument("--reason", default="")
    a = ap.parse_args()
    c = login(a.market.rstrip("/"), a.user)

    if a.command == "order":
        if not a.agent or not a.payer:
            sys.exit("--agent 와 --payer 가 필요합니다")
        try:
            payload = json.loads(a.input)
        except ValueError:
            sys.exit(f"{BAD} --input 이 JSON 이 아닙니다")
        r = c.post(f"/api/v1/agents/{a.agent}/hsp-order", json={"input": payload, "payer": a.payer})
        body = r.json()
        if r.status_code != 402:
            show(f"{BAD} 주문을 만들지 못했습니다 (HTTP {r.status_code})", body)
            return 1
        print(f"{OK} 주문 생성: {body['agent']['name']} · {body['amount_usd']} USD · {body['network']} {body['coin']}")
        print(f"  invocation_id {body['invocation_id']}\n  flow_id       {body['flow_id']}\n  받는 주소     {body['pay_to']}")
        print(f"\n결제(직접 실행, 지갑 키는 --key-file 또는 --payer 로 지정):\n  .venv/bin/python {body['pay_with']} --key-file <키 파일>")
        print(f"\n결제 뒤:\n  .venv/bin/python scripts/a2a-buy.py redeem --invocation {body['invocation_id']}")
        return 0

    if not a.invocation:
        sys.exit("--invocation 이 필요합니다")
    if a.command == "redeem":
        r = c.post(f"/api/v1/invocations/{a.invocation}/redeem")
        body = r.json()
        if r.status_code == 402:
            print(f"{BAD} 아직 실행하지 않았습니다: {body.get('message')} (HSP 상태 {body.get('hsp_status')})")
            return 1
        if r.status_code != 200:
            show(f"{BAD} 결과를 받지 못했습니다 (HTTP {r.status_code})", body)
            return 1
        receipt = body.get("receipt") or {}
        print(f"{OK} 결제 확인: {receipt.get('amount')} USD · 거래 {receipt.get('tx_hash')} (chain {receipt.get('chain_id')})")
        show("결과", body.get("result"))
        return 0

    if not a.score:
        sys.exit("--score 가 필요합니다")
    r = c.post("/api/v1/me/reviews", json={"invocation_id": a.invocation, "score": a.score, "reason": a.reason})
    body = r.json()
    if r.status_code != 201:
        show(f"{BAD} 리뷰가 받아들여지지 않았습니다 (HTTP {r.status_code})", body)
        return 1
    credit, onchain = body.get("credit") or {}, body.get("onchain")
    print(f"{OK} 리뷰 {body['status']} · 판매자 등급 {credit.get('tier')} (리뷰 {credit.get('counted')}개)")
    print(f"  체인 기록: {onchain['status'] if onchain else '꺼져 있음'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
