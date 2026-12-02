#!/usr/bin/env python3
"""구매 에이전트 쪽 흐름: 마켓의 판매 에이전트를 HSP MCP 결제로 사서 쓰고 리뷰한다.

    # 1) 주문: 마켓이 가격 상한을 확인하고 HSP 주문을 만든다. 결제 명령을 알려 준다
    .venv/bin/python scripts/a2a-buy.py order --agent permit-audit --payer 0x<결제 지갑> --input '{"items": [...]}'
    # 2) 결제: 알려 준 명령(scripts/hsp-mcp-pay.py --flow …)을 직접 실행한다. 서명 전 대조를 거친다
    # 3) 결과 받기: HSP 가 그 주문의 결제를 확인해 준 뒤에만 판매 에이전트가 실행된다
    .venv/bin/python scripts/a2a-buy.py redeem --invocation inv_…
    # 4) 리뷰: 결제한 지갑의 리뷰로 기록된다. --policy 와 --key-file 을 주면 체인 기록까지 간다:
    #    마켓이 결제를 보증한 서명 대상을 받아, 내 점수·글·지갑·컨트랙트와 대조한 뒤 결제 지갑으로 서명한다.
    #    체인에는 결제한 지갑이 쓴 리뷰로 남는다(가스는 마켓이 낸다)
    .venv/bin/python scripts/a2a-buy.py review --invocation inv_… --score 5 --reason "…" \\
        [--policy policy.json --key-file <키 파일>]

    # 한 번에(사람 입력 없음): 판매자 확인 → 주문 → 정책에 따른 자동 결제 → 결과 받기
    .venv/bin/python scripts/a2a-buy.py buy --agent sign-explainer --payer 0x<결제 지갑> --input '{…}' \\
        --policy policy.json --key-file <키 파일> [--proxy socks5h://127.0.0.1:1080]

buy 는 지갑 주인이 쓴 정책 파일(hspkit.auto_pay)로만 움직인다. 등급이 낮거나 평점이 나쁜 판매자, 정책에 없는
받는 주소, 한도를 넘는 가격이면 주문·결제 전에 멈춘다. 결제 직전의 대조와 체인 확인은 hsp-mcp-pay.py --auto 가 한다.

결제 키는 hsp-mcp-pay.py 만 다룬다. 리뷰에 서명할 때만 이 스크립트가 키 파일을 읽는다(대조가 끝난 뒤, 서명 직전에).
마켓에는 계정으로 로그인한다(비밀번호는 MARKET_PASSWORD 환경변수 또는 입력).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx

OK, BAD = "\033[32m✔\033[0m", "\033[31m✖\033[0m"
ROOT = Path(__file__).resolve().parent.parent
PURCHASES = ROOT / "logs" / "a2a-purchases"      # what this buyer saw when it ordered: one file per invocation
PAYMENTS = ROOT / "logs" / "hsp-mcp-payments"    # what its wallet paid, written by hsp-mcp-pay.py: one file per flow
_NAME = re.compile(r"[A-Za-z0-9_-]{1,80}")


def note_purchase(body: dict, agent_id: str, seller: str, payer: str) -> None:
    """Written when the order is made, before anything is paid: the seller address this buyer was shown. A review
    is later signed only for that address (review_to_sign)."""
    if not _NAME.fullmatch(str(body.get("invocation_id") or "")):
        return
    PURCHASES.mkdir(parents=True, exist_ok=True)
    for other in PURCHASES.glob("*.json"):  # one payment, one purchase: a flow this buyer already noted is not taken again
        if other.stem != body["invocation_id"] and json.loads(other.read_text(encoding="utf-8")).get("flow_id") == body.get("flow_id"):
            sys.exit(f"{BAD} 이 주문의 결제 id 는 내가 앞서 한 다른 구매({other.stem})의 것입니다. 진행하지 않습니다")
    note = {"invocation_id": body["invocation_id"], "flow_id": body.get("flow_id"), "agent_id": agent_id, "seller": seller,
            "payer": payer, "amount_usd": body.get("amount_usd")}
    try:
        with (PURCHASES / f"{body['invocation_id']}.json").open("x", encoding="utf-8") as f:  # never over an earlier note
            f.write(json.dumps(note, ensure_ascii=False, indent=1) + "\n")
    except FileExistsError:
        if json.loads((PURCHASES / f"{body['invocation_id']}.json").read_text(encoding="utf-8")) != note:
            sys.exit(f"{BAD} 주문 id {body['invocation_id']} 는 내가 앞서 다른 내용으로 적어 둔 구매입니다. 진행하지 않습니다")


def bought(a: argparse.Namespace, payer: str) -> dict:
    """This buyer's own record of a purchase: the seller address from its order note, the settlement transaction
    and the amount from its wallet's payment record (HSP's answer to the wallet, not the market's word). Flags
    fill in a purchase made without these files. Missing pieces stay missing: review_to_sign then refuses."""
    out: dict = {}
    note = PURCHASES / f"{a.invocation}.json"
    if _NAME.fullmatch(a.invocation or "") and note.exists():
        seen = json.loads(note.read_text(encoding="utf-8"))
        if str(seen.get("payer") or "").lower() == payer.lower():
            out["seller"] = seen.get("seller")
            paid = PAYMENTS / f"{seen.get('flow_id')}.json"
            if _NAME.fullmatch(str(seen.get("flow_id") or "")) and paid.exists():
                rec = json.loads(paid.read_text(encoding="utf-8"))
                pay = rec.get("payment") or {}
                if rec.get("outcome") == "settled" and str(rec.get("payer") or "").lower() == payer.lower():
                    # the chain as HSP named it ("eip155:11155111"); the wallet's own note of it must not disagree
                    named = re.fullmatch(r"eip155:(\d+)", str(pay.get("chain") or ""))
                    chain = int(named.group(1)) if named else None
                    if chain is not None and rec.get("chain_id") in (None, chain):
                        out["payment_chain_id"] = chain
                    out.update(payment_tx=pay.get("tx_signature"), paid_usd=pay.get("usd_pay_amount") or pay.get("usd_amount"))
    for key, flag in (("seller", a.seller), ("payment_tx", a.payment_tx), ("payment_chain_id", a.payment_chain),
                      ("paid_usd", a.paid_usd)):
        if flag is not None:
            out[key] = flag
    return out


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
    ap.add_argument("command", choices=["order", "redeem", "review", "buy"])
    ap.add_argument("--market", default=os.environ.get("MARKET_URL", "http://127.0.0.1:4100"))
    ap.add_argument("--user", default=os.environ.get("MARKET_USER", "demo"))
    ap.add_argument("--agent", help="판매 에이전트 id")
    ap.add_argument("--input", default="{}", help="에이전트 입력(JSON)")
    ap.add_argument("--payer", help="결제할 지갑 주소")
    ap.add_argument("--invocation", help="주문 때 받은 invocation_id")
    ap.add_argument("--score", type=int)
    ap.add_argument("--reason", default="")
    ap.add_argument("--review-id", help="review: 이미 낸 리뷰에 서명만 할 때 그 리뷰 id (점수·글은 그때와 같게)")
    ap.add_argument("--policy", help="buy, review: 지갑 주인의 정책 파일")
    ap.add_argument("--key-file", help="buy: 결제 지갑의 키 파일(hsp-mcp-pay.py 에 그대로 넘긴다). review: 리뷰 서명에 쓴다")
    ap.add_argument("--proxy", default=os.environ.get("HSP_PROXY_URL"), help="buy: HSP 고정 IP 프록시")
    ap.add_argument("--seller", help="review: 살 때 본 판매자 정산 주소(주문 기록이 없는 구매일 때)")
    ap.add_argument("--payment-tx", help="review: 내 지갑의 결제 거래 해시(결제 기록이 없는 구매일 때)")
    ap.add_argument("--payment-chain", type=int, help="review: 그 거래의 체인 id")
    ap.add_argument("--paid-usd", help="review: 내가 낸 금액(USD)")
    a = ap.parse_args()
    if a.command == "buy":
        if not (a.agent and a.payer and a.policy and a.key_file):
            sys.exit("buy 에는 --agent, --payer, --policy, --key-file 이 필요합니다")
        import asyncio

        from hspkit.auto_pay import ChainView, PolicyError, load_policy, seller_chain_reason, seller_ok
        try:
            rules, payload = load_policy(a.policy), json.loads(a.input)
        except (PolicyError, ValueError) as e:
            sys.exit(f"{BAD} {e}")
    c = login(a.market.rstrip("/"), a.user)

    if a.command == "buy":
        agent = c.get(f"/api/v1/agents/{a.agent}")
        if agent.status_code != 200:
            sys.exit(f"{BAD} 판매 에이전트를 찾지 못했습니다: {a.agent}")
        info = agent.json()
        credit, listed = info.get("credit"), (info.get("pricing") or {}).get("price")
        print(f"판매자 확인: {info.get('name')} · 등급 {(credit or {}).get('tier', '직영')} · "
              f"리뷰 {(credit or {}).get('counted', '-')}건 평균 {(credit or {}).get('average', '-')}")
        why = seller_ok(rules, credit, listed) if listed else None
        if not why and rules.review_rpc and credit and not credit.get("exempt"):
            # the market's word is not taken for it: the review contract is asked about the seller's address
            seller = (info.get("provider") or {}).get("payout_address") or ""
            claimed = sum(1 for x in info.get("reviews") or [] if (x.get("onchain") or {}).get("status") == "recorded")
            record = asyncio.run(ChainView(rules.review_rpc).review_record(rules.review_resolver, seller)) if seller else None
            print("체인의 리뷰 기록: " + (f"{record[0]}건 평균 {record[1]}" if record else "읽지 못함")
                  + f" (마켓이 체인에 기록했다고 한 것 {claimed}건, 주소 {seller or '없음'})")
            why = seller_chain_reason(rules, record, claimed, listed or "0")
        if why:
            print(f"{BAD} 사지 않습니다: {why}")
            return 1
        r = c.post(f"/api/v1/agents/{a.agent}/hsp-order", json={"input": payload, "payer": a.payer})
        body = r.json()
        if r.status_code != 402:
            show(f"{BAD} 주문을 만들지 못했습니다 (HTTP {r.status_code})", body)
            return 1
        why = seller_ok(rules, credit, body["amount_usd"])  # the price the market really asks, fee included
        if not why and (body["merchant_name"] not in rules.merchants or str(body["pay_to"]).lower() not in rules.payees):
            why = f"주문의 팀 이름·받는 주소가 정책에 없습니다: '{body['merchant_name']}' → {body['pay_to']}"
        if why:
            print(f"{BAD} 결제하지 않습니다: {why}")
            return 1
        note_purchase(body, a.agent, (info.get("provider") or {}).get("payout_address") or "", a.payer)
        print(f"{OK} 주문 {body['flow_id']} · {body['amount_usd']} USD · invocation {body['invocation_id']} → 정책에 따라 결제합니다")
        pay = [sys.executable, str(Path(__file__).with_name("hsp-mcp-pay.py")), "--flow", body["flow_id"],
               "--merchant", body["merchant_name"], "--pay-to", body["pay_to"], "--amount", body["amount_usd"],
               "--network", body["network"], "--coin", body["coin"], "--key-file", a.key_file, "--payer", a.payer,
               "--auto", "--policy", a.policy] + (["--proxy", a.proxy] if a.proxy else [])
        paid = subprocess.run(pay, check=False).returncode
        if paid in (2, 3):
            # not "not paid": the money may have moved. Buying again would pay twice
            print(f"{BAD} 결제 결과가 아직 확정되지 않았습니다. 다시 사지 마세요. 나중에 결과만 받습니다:\n"
                  f"  .venv/bin/python scripts/a2a-buy.py redeem --invocation {body['invocation_id']}")
            return 2
        if paid != 0:
            print(f"{BAD} 결제되지 않았습니다. 결과를 받지 않습니다 (invocation {body['invocation_id']})")
            return 1
        a.command, a.invocation = "redeem", body["invocation_id"]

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
        shown = c.get(f"/api/v1/agents/{a.agent}")
        note_purchase(body, a.agent, ((shown.json().get("provider") or {}).get("payout_address") or "")
                      if shown.status_code == 200 else "", a.payer)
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
            print(f"{BAD} 아직 실행하지 않았습니다: {body.get('message')} (HSP 상태 {body.get('hsp_status')})\n"
                  f"  결제했다면 다시 사지 말고 같은 명령으로 다시 받으세요: redeem --invocation {a.invocation}")
            return 2
        if r.status_code != 200:
            show(f"{BAD} 결과를 받지 못했습니다 (HTTP {r.status_code})", body)
            return 1
        receipt = body.get("receipt") or {}
        print(f"{OK} 결제 확인: {receipt.get('amount')} USD · 거래 {receipt.get('tx_hash')} (chain {receipt.get('chain_id')})")
        show("결과", body.get("result"))
        return 0

    if not a.score or not a.invocation:
        sys.exit("--invocation 과 --score 가 필요합니다")
    if a.review_id:
        review_id, onchain = a.review_id, {"status": "unsigned"}
    else:
        r = c.post("/api/v1/me/reviews", json={"invocation_id": a.invocation, "score": a.score, "reason": a.reason})
        body = r.json()
        if r.status_code != 201:
            show(f"{BAD} 리뷰가 받아들여지지 않았습니다 (HTTP {r.status_code})", body)
            return 1
        credit, onchain, review_id = body.get("credit") or {}, body.get("onchain"), body["id"]
        print(f"{OK} 리뷰 {body['status']} ({review_id}) · 판매자 등급 {credit.get('tier')} (리뷰 {credit.get('counted')}개)")
    if not onchain:
        print("  체인 기록: 꺼져 있음")
        return 0
    if not (a.policy and a.key_file):
        print(f"  체인 기록: {onchain['status']} — 체인에 올리려면 결제 지갑의 서명이 필요합니다 "
              f"(review --review-id {review_id} --invocation … --score … --reason … --policy … --key-file …)")
        return 0
    return sign_review(c, a, review_id)


def sign_review(c: httpx.Client, a: argparse.Namespace, review_id: str) -> int:
    """Get the market's ticket, hold it against what this buyer asked for, bought and its own node says, sign,
    hand in, and watch the chain. A signature that could not be used any more (another review of this wallet took
    its turn) is made again on a new ticket, a few times."""
    import asyncio
    import time

    from hspkit.attestation import EAS_ADDRESS, payment_ref
    from hspkit.auto_pay import ChainView, PolicyError, load_policy
    from hspkit.review_sign import review_to_sign, sign_with_key_file
    try:
        rules = load_policy(a.policy)
    except PolicyError as e:
        sys.exit(f"{BAD} {e}")
    if not (rules.review_rpc and rules.review_resolver and rules.payer):
        sys.exit(f"{BAD} 정책에 payer, review_rpc, review_resolver 가 있어야 리뷰에 서명합니다")
    view = ChainView(rules.review_rpc)
    mine = bought(a, rules.payer)

    def on_chain(wait: float) -> bool:
        for _ in range(max(1, int(wait / 2))):
            state = asyncio.run(view._call(rules.review_resolver, "reviewOf(bytes32)", ["bytes32"], [payment_ref(a.invocation)]))
            if state and int.from_bytes(state[:32], "big") > 1:
                print(f"{OK} 체인 기록 확인: uid 0x{state[:32].hex()} (작성자 = 내 지갑 {rules.payer})")
                return True
            time.sleep(2)
        return False

    for _attempt in range(4):
        r = c.post(f"/api/v1/me/reviews/{review_id}/ticket")
        ticket = r.json()
        if r.status_code == 409 and ticket.get("error") == "already_out" and ticket.get("status") == "revoked":
            print(f"{BAD} 이 결제의 리뷰는 체인에서 무효 처리됐습니다. 다시 올릴 수 없습니다")
            return 1
        if r.status_code == 409 and ticket.get("error") in ("wallet_busy", "already_out"):
            # on its way (this review, or another one of this wallet whose turn comes first): look, then ask again
            if on_chain(20):
                return 0
            continue
        if r.status_code != 200:
            show(f"{BAD} 마켓이 이 리뷰를 보증하지 않았습니다 (HTTP {r.status_code})", ticket)
            return 1

        async def ask() -> tuple:
            nonce = await view._call(EAS_ADDRESS, "getNonce(address)", ["address"], [rules.payer])
            domain = await view._call(EAS_ADDRESS, "getDomainSeparator()", [], [])
            return await view.chain_id(), domain, nonce

        chain_id, domain, nonce = asyncio.run(ask())
        digest, reasons, review = review_to_sign(
            ticket, payer=rules.payer, invocation_id=a.invocation, score=a.score, reason=a.reason,
            resolver=rules.review_resolver, chain_id=chain_id, chain_domain=domain[:32] if domain else None,
            eas_nonce=int.from_bytes(nonce[:32], "big") if nonce and len(nonce) >= 32 else None, now=time.time(),
            bought=mine)
        if digest is not None:
            vouched = asyncio.run(view._call(rules.review_resolver, "isGate(address)", ["address"], [review["gate"]]))
            if not vouched or int.from_bytes(vouched[:32], "big") != 1:
                digest, reasons = None, ["보증 서명이 정책에 적힌 리뷰 컨트랙트에 등록된 키의 것이 아닙니다"]
            elif review["gate"].lower() == rules.payer.lower():
                digest, reasons = None, ["보증 키가 내 지갑과 같습니다. 두 쪽이 서명하는 리뷰가 아닙니다"]
        if digest is None:
            print(f"{BAD} 리뷰에 서명하지 않았습니다:")
            for why in reasons:
                print(f"   - {why}")
            return 1
        print(f"{OK} 서명 전 대조 통과: 점수 {review['score']} · 판매자 {review['seller']} · "
              f"{review['amount_micros'] / 1e6:g} USD · 결제 거래 {review['payment_tx']} (chain {review['payment_chain_id']})")
        try:
            signature = sign_with_key_file(digest, a.key_file, rules.payer)
        except (OSError, ValueError, KeyError) as e:
            sys.exit(f"{BAD} 서명하지 못했습니다: {e}")
        r = c.post(f"/api/v1/me/reviews/{review_id}/signature", json={"signature": signature})
        out = r.json()
        if r.status_code == 409 and out.get("error") == "wallet_busy":
            continue
        if r.status_code != 200:
            show(f"{BAD} 마켓이 서명을 받지 않았습니다 (HTTP {r.status_code})", out)
            return 1
        print(f"{OK} 서명을 넘겼습니다. 마켓이 체인에 올립니다")
        if on_chain(40):
            return 0
    print("  아직 체인에 보이지 않습니다. 같은 명령에 --review-id 를 붙여 다시 실행하면 이어서 확인합니다")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
