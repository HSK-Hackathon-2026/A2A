#!/usr/bin/env python3
"""Buyer side of the flow: buy a seller agent on the market with an HSP MCP payment, use it, and review it.

    # 1) order: the market checks the price ceiling and creates the HSP order. It prints the payment command
    .venv/bin/python scripts/a2a-buy.py order --agent permit-audit --payer 0x<paying wallet> --input '{"items": [...]}'
    # 2) pay: run the printed command (scripts/hsp-mcp-pay.py --flow …) yourself. It runs the pre-signature checks
    # 3) collect the result: the seller agent runs only after HSP has confirmed the payment of that order
    .venv/bin/python scripts/a2a-buy.py redeem --invocation inv_…
    # 4) review: recorded as the review of the wallet that paid. With --policy and --key-file it goes on chain too:
    #    the market vouches for the payment and hands over what is to be signed; that is compared with the buyer's
    #    own score, text, wallet and contract, and then signed with the paying wallet. On chain it stands as a
    #    review written by the paying wallet (the market pays the gas)
    .venv/bin/python scripts/a2a-buy.py review --invocation inv_… --score 5 --reason "…" \\
        [--policy policy.json --key-file <key file>]

    # all in one, nobody at the keyboard: seller check → order → payment under the policy → result
    .venv/bin/python scripts/a2a-buy.py buy --agent sign-explainer --payer 0x<paying wallet> --input '{…}' \\
        --policy policy.json --key-file <key file> [--proxy socks5h://127.0.0.1:1080]

buy acts only on the policy file the wallet's owner wrote (hspkit.auto_pay). A seller with a low tier or a poor
average, a recipient address that is not in the policy, or a price over the limit stops it before any order or
payment. The checks and the chain questions right before the payment are done by hsp-mcp-pay.py --auto.

Only hsp-mcp-pay.py handles the payment key. This script reads the key file only to sign a review (after the
comparison, right before signing). It signs in to the market with an account (password from the MARKET_PASSWORD
environment variable, or typed in).

--json is for programs (scripts/a2a-agent.py reads it): the text for people goes to stderr, and the last line of
stdout is one JSON object with command, outcome (bought | refused | not_final | ordered | redeemed | reviewed |
recorded_on_chain | held | error) and, where they apply, invocation_id, flow_id, payment_tx, chain_id, amount_usd,
result (the seller's answer), reasons and review {id, status, onchain_uid, onchain_status}. Exit codes are the same
with and without it.
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

import httpx

OK, BAD = "\033[32m✔\033[0m", "\033[31m✖\033[0m"
ROOT = Path(__file__).resolve().parent.parent
PURCHASES = ROOT / "logs" / "a2a-purchases"      # what this buyer saw when it ordered: one file per invocation
PAYMENTS = ROOT / "logs" / "hsp-mcp-payments"    # what its wallet paid, written by hsp-mcp-pay.py: one file per flow
_NAME = re.compile(r"[A-Za-z0-9_-]{1,80}")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
REPORT_KEYS = ("command", "outcome", "invocation_id", "flow_id", "payment_tx", "chain_id", "amount_usd", "result",
               "reasons", "review")  # the --json object, in this order


def note_purchase(body: dict, agent_id: str, seller: str, payer: str) -> None:
    """Written when the order is made, before anything is paid: the seller address this buyer was shown. A review
    is later signed only for that address (review_to_sign)."""
    if not _NAME.fullmatch(str(body.get("invocation_id") or "")):
        return
    PURCHASES.mkdir(parents=True, exist_ok=True)
    for other in PURCHASES.glob("*.json"):  # one payment, one purchase: a flow this buyer already noted is not taken again
        if other.stem != body["invocation_id"] and json.loads(other.read_text(encoding="utf-8")).get("flow_id") == body.get("flow_id"):
            sys.exit(f"{BAD} This order's payment id is that of another purchase this buyer made earlier ({other.stem}). "
                     f"Stopping here")
    note = {"invocation_id": body["invocation_id"], "flow_id": body.get("flow_id"), "agent_id": agent_id, "seller": seller,
            "payer": payer, "amount_usd": body.get("amount_usd")}
    try:
        with (PURCHASES / f"{body['invocation_id']}.json").open("x", encoding="utf-8") as f:  # never over an earlier note
            f.write(json.dumps(note, ensure_ascii=False, indent=1) + "\n")
    except FileExistsError:
        if json.loads((PURCHASES / f"{body['invocation_id']}.json").read_text(encoding="utf-8")) != note:
            sys.exit(f"{BAD} Order id {body['invocation_id']} is already noted by this buyer as a purchase with other "
                     f"contents. Stopping here")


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
    password = os.environ.get("MARKET_PASSWORD") or getpass.getpass(f"Market password for {user}: ")
    c = httpx.Client(base_url=base, timeout=120)
    r = c.post("/api/v1/auth/login", json={"username": user, "password": password})
    if r.status_code != 200:
        sys.exit(f"{BAD} Could not sign in (HTTP {r.status_code})")
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return c


def show(title: str, body: dict) -> None:
    print(f"{title}\n{json.dumps(body, ensure_ascii=False, indent=2)}")


def plain(text: Any) -> str:
    """A line written for a terminal, as a reason for --json: no colour codes, no leading mark."""
    return _ANSI.sub("", str(text)).strip().lstrip("✔✖!").strip()


def stop(out: dict, rc: int, outcome: str, *reasons: str, **facts: Any) -> int:
    """Note how the command ended (for --json) and hand back its exit code."""
    out.update(facts, outcome=outcome)
    out["reasons"] += [r for r in reasons if r]
    return rc


def said(body: Any) -> list[str]:
    """The reasons in a market answer that was not a yes: its message, and each violation it lists."""
    if not isinstance(body, dict):
        return []
    found = []
    for key in ("message", "detail"):
        value = body.get(key)
        if isinstance(value, str) and value:
            found.append(value)
        elif value:  # a list of validation errors
            found.append(json.dumps(value, ensure_ascii=False)[:400])
    found += [f"[{v.get('code')}] {v.get('detail')}" for v in body.get("violations") or [] if isinstance(v, dict)]
    return found or ([str(body["error"])] if body.get("error") else [])


def no(status: int) -> str:
    """The outcome of a market answer that was not a yes: it said no (4xx), or something broke on the way."""
    return "refused" if 400 <= status < 500 else "error"


def run_payment(cmd: list[str], collect: bool) -> tuple[int, list[str]]:
    """Run hsp-mcp-pay.py. It writes its record file and its text for people as always. With --json none of that
    text may reach stdout (the last line there is this script's), so it is collected and passed on to stderr; its
    lines come back for why_unpaid."""
    if not collect:
        return subprocess.run(cmd, check=False).returncode, []
    done = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                          errors="replace")
    sys.stderr.write(done.stdout or "")
    return done.returncode, [_ANSI.sub("", line).strip() for line in (done.stdout or "").splitlines()]


def why_unpaid(flow_id: Any, lines: list[str]) -> list[str]:
    """hsp-mcp-pay.py's own account of a payment that did not end as paid, for --json: the result in the record it
    keeps for the order when it wrote one (it does whenever a signature may exist), else the lines it marked as
    failures, else its last lines."""
    record = PAYMENTS / f"{flow_id}.json"
    if _NAME.fullmatch(str(flow_id or "")) and record.exists():
        try:
            seen = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = None
        if isinstance(seen, dict) and seen.get("outcome"):
            failed = [f"[{c.get('code')}] {c.get('detail')}" for c in seen.get("checks") or []
                      if isinstance(c, dict) and c.get("ok") is False]
            return [f"payment {seen['outcome']}" + (f": {seen['reason']}" if seen.get("reason") else ""), *failed[:5]]
    marked = [line.split("✖", 1)[1].strip() for line in lines if "✖" in line]
    return marked or [line for line in lines if line][-3:]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["order", "redeem", "review", "buy"])
    ap.add_argument("--market", default=os.environ.get("MARKET_URL", "http://127.0.0.1:4100"))
    ap.add_argument("--user", default=os.environ.get("MARKET_USER", "buyer"),
                    help="market account (default: buyer, the account for a self-custody buyer)")
    ap.add_argument("--agent", help="seller agent id")
    ap.add_argument("--input", default="{}", help="agent input (JSON)")
    ap.add_argument("--payer", help="address of the paying wallet")
    ap.add_argument("--invocation", help="the invocation_id the order returned")
    ap.add_argument("--score", type=int)
    ap.add_argument("--reason", default="")
    ap.add_argument("--review-id", help="review: only sign a review already submitted, by its id (same score and text as then)")
    ap.add_argument("--policy", help="buy, review: the wallet owner's policy file")
    ap.add_argument("--key-file", help="buy: key file of the paying wallet (passed on to hsp-mcp-pay.py as is). review: signs the review")
    ap.add_argument("--proxy", default=os.environ.get("HSP_PROXY_URL"), help="buy: fixed-IP proxy for HSP")
    ap.add_argument("--seller", help="review: the seller's payout address shown at purchase (for a purchase without an order note)")
    ap.add_argument("--payment-tx", help="review: hash of the paying wallet's payment transaction (for a purchase without a payment record)")
    ap.add_argument("--payment-chain", type=int, help="review: chain id of that transaction")
    ap.add_argument("--paid-usd", help="review: the amount paid (USD)")
    ap.add_argument("--json", action="store_true",
                    help="for programs: text for people goes to stderr, the last line of stdout is one JSON object")
    a = ap.parse_args()
    out: dict = {"command": a.command, "reasons": []}
    if not a.json:
        return run(a, out)
    try:
        with contextlib.redirect_stdout(sys.stderr):  # stdout carries the one JSON line and nothing else
            rc = run(a, out)
    except SystemExit as e:  # a sys.exit(message) further down: the same exit code, and the message as the reason
        rc = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            out["reasons"].append(plain(e.code))
    except Exception as e:  # noqa: BLE001 - whatever stopped the run, the caller still gets its one line
        traceback.print_exc()
        rc = 1
        out["reasons"].append(f"{type(e).__name__}: {e}")
    out.setdefault("outcome", "error")  # nothing below said how it ended: it did not end well
    print(json.dumps(report(out), ensure_ascii=False))
    return rc


def report(out: dict) -> dict:
    """The --json object: only the keys that apply, in a fixed order. ``result`` stays whenever the seller answered,
    whatever it answered."""
    kept = {k: out[k] for k in REPORT_KEYS if k in out and (k == "result" or out[k] not in (None, [], {}, ""))}
    if "review" in kept:
        kept["review"] = {k: kept["review"][k] for k in ("id", "status", "onchain_uid", "onchain_status")
                          if kept["review"].get(k) is not None}
        if not kept["review"]:
            del kept["review"]
    return kept


def run(a: argparse.Namespace, out: dict) -> int:
    """The command itself. ``out`` collects what --json reports."""
    if a.command == "buy":
        if not (a.agent and a.payer and a.policy and a.key_file):
            sys.exit("buy needs --agent, --payer, --policy and --key-file")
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
            out["outcome"] = "refused"
            sys.exit(f"{BAD} Seller agent not found: {a.agent}")
        info = agent.json()
        # a fixed price, or None for a seller that prices by size (a price list): then the seller rules that
        # depend on the price are judged on the price the order really asks, once it is known
        credit, listed = info.get("credit"), (info.get("pricing") or {}).get("price")
        listed = str(listed) if listed not in (None, "") else None
        print(f"Seller check: {info.get('name')} · tier {(credit or {}).get('tier', 'market-run')} · "
              f"reviews {(credit or {}).get('counted', '-')}, average {(credit or {}).get('average', '-')} · "
              f"price {listed or info.get('price_summary') or '?'}")
        chain: tuple | None = None  # (record, claimed) when the review contract was asked
        if rules.review_rpc and credit and not credit.get("exempt"):
            # the market's word is not taken for it: the review contract is asked about the seller's address
            seller = (info.get("provider") or {}).get("payout_address") or ""
            claimed = sum(1 for x in info.get("reviews") or [] if (x.get("onchain") or {}).get("status") == "recorded")
            record = asyncio.run(ChainView(rules.review_rpc).review_record(rules.review_resolver, seller)) if seller else None
            print("On-chain review record: " + (f"reviews {record[0]}, average {record[1]}" if record else "could not be read")
                  + f" (the market reports {claimed} recorded on chain, address {seller or 'none'})")
            chain = (record, claimed)
        why = seller_ok(rules, credit, listed) if listed else None
        if not why and chain is not None and listed:
            why = seller_chain_reason(rules, chain[0], chain[1], listed)
        if why:
            print(f"{BAD} Not buying: {why}")
            return stop(out, 1, "refused", why)
        r = c.post(f"/api/v1/agents/{a.agent}/hsp-order", json={"input": payload, "payer": a.payer, "client": "cli"})
        body = r.json()
        if r.status_code != 402:
            show(f"{BAD} Could not create the order (HTTP {r.status_code})", body)
            return stop(out, 1, no(r.status_code), f"Could not create the order (HTTP {r.status_code})", *said(body))
        out.update(invocation_id=body["invocation_id"], flow_id=body["flow_id"], amount_usd=body["amount_usd"],
                   chain_id=body.get("chain_id"))
        why = seller_ok(rules, credit, body["amount_usd"])  # the price the market really asks, fee included
        if not why and chain is not None:
            why = seller_chain_reason(rules, chain[0], chain[1], body["amount_usd"])
        if not why and (body["merchant_name"] not in rules.merchants or str(body["pay_to"]).lower() not in rules.payees):
            why = f"The order's team name or recipient address is not in the policy: '{body['merchant_name']}' → {body['pay_to']}"
        if why:
            print(f"{BAD} Not paying: {why}")
            return stop(out, 1, "refused", why)
        note_purchase(body, a.agent, (info.get("provider") or {}).get("payout_address") or "", a.payer)
        print(f"{OK} Order {body['flow_id']} · {body['amount_usd']} USD · invocation {body['invocation_id']} → paying under the policy")
        pay = [sys.executable, str(Path(__file__).with_name("hsp-mcp-pay.py")), "--flow", body["flow_id"],
               "--merchant", body["merchant_name"], "--pay-to", body["pay_to"], "--amount", body["amount_usd"],
               "--network", body["network"], "--coin", body["coin"], "--key-file", a.key_file, "--payer", a.payer,
               "--auto", "--policy", a.policy] + (["--proxy", a.proxy] if a.proxy else [])
        paid, pay_lines = run_payment(pay, a.json)
        if paid in (2, 3):
            # not "not paid": the money may have moved. Buying again would pay twice
            print(f"{BAD} The payment's outcome is not final yet. Do not buy again. Collect the result later:\n"
                  f"  .venv/bin/python scripts/a2a-buy.py redeem --invocation {body['invocation_id']}")
            return stop(out, 2, "not_final", "The payment's outcome is not final yet. Do not buy again; collect the result "
                        "later with redeem", *(why_unpaid(body["flow_id"], []) if a.json else []))
        if paid != 0:
            print(f"{BAD} Not paid. No result is collected (invocation {body['invocation_id']})")
            return stop(out, 1, "refused", "Not paid", *(why_unpaid(body["flow_id"], pay_lines) if a.json else []))
        out["outcome"] = "not_final"  # paid: until the result is in hand, whatever stops this run, it is not over
        a.command, a.invocation = "redeem", body["invocation_id"]

    if a.command == "order":
        if not a.agent or not a.payer:
            sys.exit("--agent and --payer are needed")
        try:
            payload = json.loads(a.input)
        except ValueError:
            sys.exit(f"{BAD} --input is not JSON")
        r = c.post(f"/api/v1/agents/{a.agent}/hsp-order", json={"input": payload, "payer": a.payer, "client": "cli"})
        body = r.json()
        if r.status_code != 402:
            show(f"{BAD} Could not create the order (HTTP {r.status_code})", body)
            return stop(out, 1, no(r.status_code), f"Could not create the order (HTTP {r.status_code})", *said(body))
        shown = c.get(f"/api/v1/agents/{a.agent}")
        note_purchase(body, a.agent, ((shown.json().get("provider") or {}).get("payout_address") or "")
                      if shown.status_code == 200 else "", a.payer)
        print(f"{OK} Order created: {body['agent']['name']} · {body['amount_usd']} USD · {body['network']} {body['coin']}")
        print(f"  invocation_id {body['invocation_id']}\n  flow_id       {body['flow_id']}\n  recipient     {body['pay_to']}")
        print(f"\nPay (run it yourself; name the wallet key with --key-file or --payer):\n  .venv/bin/python {body['pay_with']} --key-file <key file>")
        print(f"\nAfter paying:\n  .venv/bin/python scripts/a2a-buy.py redeem --invocation {body['invocation_id']}")
        return stop(out, 0, "ordered", invocation_id=body["invocation_id"], flow_id=body["flow_id"],
                    amount_usd=body["amount_usd"], chain_id=body.get("chain_id"))

    if not a.invocation:
        sys.exit("--invocation is needed")
    out["invocation_id"] = a.invocation
    if a.command == "redeem":
        r = c.post(f"/api/v1/invocations/{a.invocation}/redeem")
        body = r.json()
        if r.status_code == 402:
            print(f"{BAD} Not run yet: {body.get('message')} (HSP status {body.get('hsp_status')})\n"
                  f"  If you paid, do not buy again. Collect it with the same command: redeem --invocation {a.invocation}")
            return stop(out, 2, "not_final", f"Not run yet: {body.get('message')} (HSP status {body.get('hsp_status')})")
        if r.status_code != 200:
            show(f"{BAD} Could not collect the result (HTTP {r.status_code})", body)
            # the market could not ask HSP just now: the order stands, and the same call can be made again
            later = isinstance(body, dict) and body.get("error") == "hsp_unreachable"
            return stop(out, 1, "not_final" if later else no(r.status_code),
                        f"Could not collect the result (HTTP {r.status_code})", *said(body))
        receipt = body.get("receipt") or {}
        print(f"{OK} Payment confirmed: {receipt.get('amount')} USD · transaction {receipt.get('tx_hash')} (chain {receipt.get('chain_id')})")
        show("Result", body.get("result"))
        return stop(out, 0, "bought" if out["command"] == "buy" else "redeemed", payment_tx=receipt.get("tx_hash"),
                    flow_id=out.get("flow_id") or receipt.get("flow_id"), chain_id=receipt.get("chain_id") or out.get("chain_id"),
                    amount_usd=out.get("amount_usd") or receipt.get("amount"), result=body.get("result"))

    if not a.score or not a.invocation:
        sys.exit("--invocation and --score are needed")
    review: dict = out.setdefault("review", {})
    if a.review_id:
        review_id, onchain = a.review_id, {"status": "unsigned"}
    else:
        r = c.post("/api/v1/me/reviews", json={"invocation_id": a.invocation, "score": a.score, "reason": a.reason})
        body = r.json()
        if r.status_code != 201:
            show(f"{BAD} The review was not accepted (HTTP {r.status_code})", body)
            return stop(out, 1, no(r.status_code), f"The review was not accepted (HTTP {r.status_code})", *said(body))
        credit, onchain, review_id = body.get("credit") or {}, body.get("onchain"), body["id"]
        print(f"{OK} Review {body['status']} ({review_id}) · seller tier {credit.get('tier')} (reviews: {credit.get('counted')})")
        # the market has stored it from here on, whatever becomes of the on-chain part. "held": its operator looks first
        review["status"] = body["status"]
        out["outcome"] = "held" if body["status"] == "held" else "reviewed"
        if body["status"] == "held":
            out["reasons"].append("The market holds this review for its operator to look at"
                                  + (f" ({', '.join(map(str, body['flags']))})" if body.get("flags") else ""))
    review.update(id=review_id, onchain_status=(onchain or {}).get("status"))
    if not onchain:
        print("  On-chain record: off")
        return 0
    if not (a.policy and a.key_file):
        print(f"  On-chain record: {onchain['status']} — writing it on chain needs the paying wallet's signature "
              f"(review --review-id {review_id} --invocation … --score … --reason … --policy … --key-file …)")
        out.setdefault("outcome", "reviewed")  # with --review-id nothing was sent: the review is as it was
        return 0
    return sign_review(c, a, review_id, out)


def sign_review(c: httpx.Client, a: argparse.Namespace, review_id: str, out: dict) -> int:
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
        sys.exit(f"{BAD} A review is signed only when the policy has payer, review_rpc and review_resolver")
    view = ChainView(rules.review_rpc)
    mine = bought(a, rules.payer)
    review: dict = out.setdefault("review", {})

    def not_on_chain(rc: int, *reasons: str, otherwise: str = "refused") -> int:
        """The on-chain part did not happen. A review the market stored in this run stays what it was ("reviewed"
        or "held"); with --review-id nothing was stored here, so the outcome is ``otherwise``."""
        return stop(out, rc, out.get("outcome") or otherwise, *reasons)

    def on_chain(wait: float) -> bool:
        for _ in range(max(1, int(wait / 2))):
            state = asyncio.run(view._call(rules.review_resolver, "reviewOf(bytes32)", ["bytes32"], [payment_ref(a.invocation)]))
            if state and int.from_bytes(state[:32], "big") > 1:
                print(f"{OK} Seen on chain: uid 0x{state[:32].hex()} (written by the paying wallet {rules.payer})")
                review.update(onchain_uid="0x" + state[:32].hex(), onchain_status="recorded")
                out["outcome"] = "recorded_on_chain"
                return True
            time.sleep(2)
        return False

    for _attempt in range(4):
        r = c.post(f"/api/v1/me/reviews/{review_id}/ticket")
        ticket = r.json()
        if r.status_code == 409 and ticket.get("error") == "already_out" and ticket.get("status") == "revoked":
            print(f"{BAD} The review of this payment was voided on chain. It cannot be written again")
            review["onchain_status"] = "revoked"
            return not_on_chain(1, "The review of this payment was voided on chain. It cannot be written again")
        if r.status_code == 409 and ticket.get("error") in ("wallet_busy", "already_out"):
            # on its way (this review, or another one of this wallet whose turn comes first): look, then ask again
            if on_chain(20):
                return 0
            continue
        if r.status_code != 200:
            show(f"{BAD} The market did not vouch for this review (HTTP {r.status_code})", ticket)
            return not_on_chain(1, f"The market did not vouch for this review (HTTP {r.status_code})", *said(ticket),
                                otherwise=no(r.status_code))

        async def ask() -> tuple:
            nonce = await view._call(EAS_ADDRESS, "getNonce(address)", ["address"], [rules.payer])
            domain = await view._call(EAS_ADDRESS, "getDomainSeparator()", [], [])
            return await view.chain_id(), domain, nonce

        chain_id, domain, nonce = asyncio.run(ask())
        digest, reasons, review_data = review_to_sign(
            ticket, payer=rules.payer, invocation_id=a.invocation, score=a.score, reason=a.reason,
            resolver=rules.review_resolver, chain_id=chain_id, chain_domain=domain[:32] if domain else None,
            eas_nonce=int.from_bytes(nonce[:32], "big") if nonce and len(nonce) >= 32 else None, now=time.time(),
            bought=mine)
        if digest is not None:
            vouched = asyncio.run(view._call(rules.review_resolver, "isGate(address)", ["address"], [review_data["gate"]]))
            if not vouched or int.from_bytes(vouched[:32], "big") != 1:
                digest, reasons = None, ["The voucher is not signed by a key registered as a gate on the review contract "
                                         "named in the policy"]
            elif review_data["gate"].lower() == rules.payer.lower():
                digest, reasons = None, ["The gate key is the buyer's own wallet. That is not a review signed by two parties"]
        if digest is None:
            print(f"{BAD} The review was not signed:")
            for why in reasons:
                print(f"   - {why}")
            return not_on_chain(1, "The review was not signed", *reasons)
        print(f"{OK} Checks before signing passed: score {review_data['score']} · seller {review_data['seller']} · "
              f"{review_data['amount_micros'] / 1e6:g} USD · payment transaction {review_data['payment_tx']} "
              f"(chain {review_data['payment_chain_id']})")
        try:
            signature = sign_with_key_file(digest, a.key_file, rules.payer)
        except (OSError, ValueError, KeyError) as e:
            sys.exit(f"{BAD} Could not sign: {e}")
        r = c.post(f"/api/v1/me/reviews/{review_id}/signature", json={"signature": signature})
        answer = r.json()
        if r.status_code == 409 and answer.get("error") == "wallet_busy":
            continue
        if r.status_code != 200:
            show(f"{BAD} The market did not accept the signature (HTTP {r.status_code})", answer)
            return not_on_chain(1, f"The market did not accept the signature (HTTP {r.status_code})", *said(answer),
                                otherwise=no(r.status_code))
        print(f"{OK} Signature handed over. The market writes it on chain")
        if on_chain(40):
            return 0
    print("  Not visible on chain yet. Run the same command again with --review-id to go on checking")
    return stop(out, 2, "not_final", "Not visible on chain yet. Run review again with --review-id to go on checking")


if __name__ == "__main__":
    raise SystemExit(main())
