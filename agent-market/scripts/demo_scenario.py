#!/usr/bin/env python3
"""AgentPort · Delego — live rehearsal of the demo story, in the order a presenter shows it, with the page to open
at each step (one service on :4100: AgentPort `/`, Delego `/delego`, the Spend Guard built in).

    .venv/bin/python agent-market/scripts/demo_scenario.py             # against the running service (real HSP QA)
    .venv/bin/python agent-market/scripts/demo_scenario.py --offline   # the same story on the in-process fakes
    .venv/bin/python agent-market/scripts/demo_scenario.py --no-llm    # without the gemma4 step

1 onboarding and the market (tiers, reviews) → 2 a call from the console → 3 the same task delegated to Delego
(gemma4) → 4 spend policy: refusal and approval → 5 a seller with a bad record refused → 6 attack demo →
7 operator console → 8 an on-chain review record read from HashKey Chain testnet.

Live, the console call creates a real HSP QA order; when the paying wallet holds no Sepolia USDC the story stops at
the payment chain's balance check (shown as "needs funds", not as a failure) and carries on. --offline completes
every payment. Exits with code 1 if a step fails.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feature_check as fc  # noqa: E402 - the checklist's helpers and offline stack

OK, BAD, WAIT = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m…\033[0m"
failures = 0


def step(title: str, *pages: str) -> None:
    print(f"\n\033[1m■ {title}\033[0m")
    for p in pages:
        print(f"   open {fc.C.base}{p}")


def check(label: str, cond: bool, detail: str = "") -> None:
    global failures
    print(f"  {OK if cond else BAD} {label}" + (f"  — {detail}" if detail else ""), flush=True)
    if not cond:
        failures += 1


def needs(label: str, detail: str) -> None:
    print(f"  {WAIT} {label}  — {detail}", flush=True)


def show_events(events: list[dict[str, Any]]) -> None:
    for e in events:
        extra = e.get("tx_hash") or e.get("detail") or e.get("flow_id") or ""
        print(f"     · [{e.get('step')}/{e.get('status')}] {e.get('title')} {str(extra)[:100]}")


def only_funds(r: dict[str, Any]) -> bool:
    """Refused before signing, and only because the paying wallet has no money on the payment chain."""
    return r.get("status") == "blocked" and {v.get("code") for v in (r.get("decision") or {}).get("violations") or []} \
        <= {"CHAIN_CHECK", "SIGNATURE_VALIDITY"} and "CHAIN_CHECK" in fc.codes(r.get("decision"))


def violations(r: dict[str, Any]) -> str:
    return "; ".join(f"{v['code']}: {v.get('detail')}" for v in (r.get("decision") or {}).get("violations") or [])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="run the story on an in-process market (fake HSP and chain)")
    ap.add_argument("--base", default=os.environ.get("AGENT_MARKET_URL", "http://localhost:4100"))
    ap.add_argument("--no-llm", action="store_true", help="skip the gemma4 step")
    args = ap.parse_args()
    fc.C.no_llm = args.no_llm
    if args.offline:
        fc.C.mode = "offline"
        fc.start_offline(args.no_llm)
        logging.disable(logging.WARNING)  # the in-process market's own log lines are not part of the story
    else:
        fc.C.mode, fc.C.base = "live", args.base.rstrip("/")
        try:
            httpx.get(f"{fc.C.base}/healthz", timeout=10).raise_for_status()
        except httpx.HTTPError as e:
            print(f"The service at {fc.C.base} does not answer ({e}). Start it with scripts/dev-all.sh, or use --offline.")
            return 1
    try:
        story(args)
    finally:
        if args.offline:
            fc.stop_offline()
    print(f"\nResult: {'every step as expected' if not failures else f'{failures} step(s) failed'}")
    return 1 if failures else 0


def story(args: argparse.Namespace) -> None:
    base = fc.C.base
    sysinfo = fc.system()
    hsp = sysinfo["hsp"]
    print(f"AgentPort · Delego demo · {fc.C.mode} · {base}\nHSP {hsp['mcp_url']} (reachable {hsp['reachable']}) · team "
          f"'{hsp['merchant']}' → pay-to {hsp['pay_to']} · {hsp['network']} {hsp['coin']} · model {sysinfo['llm']['model']} "
          f"(available {sysinfo['llm']['available']})")
    demo, admin = fc.login("demo"), fc.login("admin")
    me = demo.get("/api/v1/auth/me").json()["user"]
    wallet = me["wallet_address"]

    # ------------------------------------------------------------------ 1
    step("1. Onboarding and the market: sellers with credit tiers and reviews", "/", "/market", "/agents/permit-audit")
    agents = httpx.get(f"{base}/api/v1/agents", timeout=30).json()
    for a in agents:
        c = a.get("credit") or {}
        if not c.get("exempt"):
            print(f"     · {a['id']:<18} {c.get('tier'):<9} {c.get('counted')} reviews, avg {c.get('average') or '-':<5} "
                  f"ceiling ${c.get('max_price_usd')}")
    tiers = {a["id"]: (a.get("credit") or {}).get("tier") for a in agents}
    check("Demo sellers listed with tiers from their labelled history",
          tiers.get("permit-audit") == "SILVER" and tiers.get("fee-calculator") == "BRONZE" and tiers.get("quick-sum") == "NEW",
          f"{len(agents)} agents · market-run agents are exempt (PLATFORM)")
    w = demo.get("/api/v1/me/wallet").json()
    bal = (w["wallet"].get("balances") or [{}])[0]
    check("The demo account's wallet: Sepolia USDC read on chain, faucet link", bal.get("token") == "USDC",
          f"{wallet} · {bal.get('amount')} {bal.get('token')} · faucet {w['network']['faucet_url']}")

    # ------------------------------------------------------------------ 2
    step("2. A call from the console: HSP order → pre-signature checks → signature → HSP → result",
         "/agents/fee-calculator", "/delego/guard")
    agent, inp = fc.CHEAP
    r = fc.call(demo, agent, inp)
    show_events(r.get("events") or [])
    d = r.get("decision") or {}
    passed = sum(1 for x in d.get("checks") or [] if x.get("ok"))
    if r.get("status") == "succeeded":
        rc = r.get("receipt") or {}
        check("Paid on HSP and the result redeemed", bool(rc.get("tx_hash")),
              f"{json.dumps(r.get('result'))[:80]} · ${rc.get('amount')} · {rc.get('explorer_url')}")
        rv = demo.post("/api/v1/me/reviews", json={"invocation_id": r["invocation_id"], "score": 5, "reason": "Correct fee"})
        check("Reviewed by the payer", rv.status_code == 201, f"status {rv.json().get('status')}")
    elif fc.C.mode == "live" and only_funds(r):
        presign = [x for x in d.get("checks") or [] if str(x.get("code")).startswith(("ORDER_", "QUOTE_", "TYPED_DATA_"))]
        check("HSP QA order created; its pre-signature checks and the spend policy passed",
              bool(d.get("flow_id")) and presign and all(x.get("ok") for x in presign),
              f"order {d.get('flow_id')} · {passed}/{len(d.get('checks') or [])} checks passed "
              f"({len(presign)} pre-signature)")
        needs("Payment stops at the payment chain: the wallet needs Sepolia USDC", violations(r)[:220] +
              f" · fund {wallet} at {fc.FAUCET}")
        if "SIGNATURE_VALIDITY" in fc.codes(d):
            check("Signature validity within the policy", False, fc.codes_detail(d, "SIGNATURE_VALIDITY") +
                  " (this machine's clock is behind HSP's; the guard has no tolerance for it)")
    else:
        check("Console call", False, f"{r.get('status')} · {r.get('error')} · {violations(r)}")

    # ------------------------------------------------------------------ 3
    step("3. The same task delegated to Delego (gemma4 inspects the seller, buys over A2A, reviews)", "/delego/chat",
         "/delego/history")
    if args.no_llm or not sysinfo["llm"]["available"]:
        needs("Delego with the model", "skipped (--no-llm or the model is not available)")
    else:
        print(f"   {WAIT} gemma4 is working (20–90 s)", flush=True)
        t0 = time.time()
        run = fc.delego(demo, fc.SCENARIOS["honest"])
        for e in run["events"]:
            if e["type"] == "tool_call":
                print(f"     · {e['tool']}({json.dumps(e.get('arguments'))[:80]})")
            elif e["type"] == "tool_result" and not e.get("free"):
                print(f"       → {e['status']} {json.dumps(e.get('result'))[:80] if e.get('result') else e.get('error') or ''}")
            elif e["type"] == "review":
                print(f"       → review {e.get('score')}/5 {e['status']}: {e.get('reason')}")
        answer = fc.answer_of(run)
        print("     · Answer:", answer[:300].replace("\n", " "))
        bought = fc.purchases(run["events"], agent)
        inspected = any(e["type"] == "tool_call" and e["tool"] == "seller_info" for e in run["events"])
        if bought and bought[0]["status"] == "succeeded":
            check(f"Delego inspected, bought and reviewed ({time.time() - t0:.0f} s)",
                  inspected and bool(fc.reviews_of(run["events"])))
        else:
            check(f"Delego inspected, tried once and reported the refusal ({time.time() - t0:.0f} s)",
                  inspected and len(bought) == 1 and bool(fc.REFUSAL.search(answer.split("— Delegated to")[0])))

    # ------------------------------------------------------------------ 4
    step("4. Spend policy: refused before signing, and a payment that waits for a person", "/delego/policy", "/delego/guard")
    r = fc.call(demo, "image-gen", {"prompt": "City night poster", "quality": "ultra"})
    check("Poster $1.32 > the $1.00 per-transaction limit → refused, nothing signed",
          r.get("status") == "blocked" and "PER_TX_LIMIT" in fc.codes(r.get("decision")) and
          not (r.get("decision") or {}).get("mandate_hash"), violations(r)[:160])
    job = fc.start(demo, "image-gen", {"prompt": "HD cat", "quality": "hd"})
    ev = fc.wait_approval(demo, job["id"])
    check("HD image $0.088 > the $0.08 approval threshold → an approval request in the Spend Guard", bool(ev),
          f"approval {ev.get('approval_id') if ev else '-'}")
    if ev:
        dec = demo.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={"note": "Demo approval"}).json()
        done = fc.wait_job(demo, job["id"], 240)
        if done["status"] == "succeeded":
            check("Approved by a person → signed, paid, result", True, f"tx {fc.short(dec.get('tx_hash'), 18)}")
        elif fc.C.mode == "live" and "CHAIN_CHECK" in fc.codes(done.get("decision")):
            appr = {a["id"]: a for a in demo.get("/api/v1/me/approvals", params={"status": "all"}).json()}
            a = appr.get(ev["approval_id"]) or {}
            check("Approved by a person in the Spend Guard", a.get("status") == "approved", f"decided by {a.get('decided_by')}")
            needs("…then the payment chain refuses it: no Sepolia USDC", fc.codes_detail(done.get("decision") or {}, "CHAIN_CHECK"))
            stale = fc.codes(done.get("decision")) & {"DUPLICATE_CART", "APPROVAL_THRESHOLD"}
            check("The refused decision names only the real cause", not stale,
                  f"the record also lists {sorted(stale)} ('This Cart Mandate has already been signed'), although "
                  "nothing was signed and a person approved it" if stale else "CHAIN_CHECK only")
        else:
            check("Approved → paid", False, f"{done['status']} · {violations(done)}")

    # ------------------------------------------------------------------ 5
    step("5. A seller with a bad record is refused (credit ceiling, the buyer's seller rules)", "/agents/premium-report",
         "/delego/policy")
    pr = httpx.get(f"{base}/api/v1/agents/premium-report", timeout=30).json()
    r = demo.post("/api/v1/agents/premium-report/invoke", json={"input": pr.get("sample_input") or {}})
    check("A NEW seller asking $2.00 (ceiling $1.00) → refused before any order", r.status_code == 403 and
          r.json().get("error") == "over_credit_cap", f"HTTP {r.status_code} {r.json().get('message', '')[:100]}")
    before = demo.get("/api/v1/me/guard").json()["wallet"]["policy"].get("min_seller_tier")
    demo.put("/api/v1/me/policy", json={"min_seller_tier": "SILVER"})
    try:
        r = fc.call(demo, agent, inp)
    finally:
        demo.put("/api/v1/me/policy", json={"min_seller_tier": before})
    check("The buyer's rule 'SILVER sellers or better' refuses a BRONZE seller at signing time",
          r.get("status") == "blocked" and "SELLER_TIER" in fc.codes(r.get("decision")),
          fc.codes_detail(r.get("decision") or {}, "SELLER_TIER")[:140])

    # ------------------------------------------------------------------ 6
    step("6. Attack demo: what the payment safety net stops (no network, no key, no money)")
    p = subprocess.run([sys.executable, str(fc.SCRIPTS / "demo-attacks.py"), "--json"], capture_output=True, text=True,
                       timeout=300, check=False)
    rows = json.loads(p.stdout) if p.stdout.strip() else []
    for row in rows:
        print(f"     · {row['scene']:<38} → {row['outcome']:<24} {row.get('stopped_by')}")
    check("Every attack scene answered as expected", bool(rows) and all(x.get("ok") for x in rows), f"{len(rows)} scenes")

    # ------------------------------------------------------------------ 7
    step("7. Operator console: rail queue, disputes, held reviews, on-chain records", "/provider")
    if fc.C.mode == "offline":
        bad = fc.call(demo, "word-stats", {"text": "one two"})
        demo.post("/api/v1/me/reviews", json={"invocation_id": bad["invocation_id"], "score": 1, "reason": "Wrong count"})
    queue, disputes = admin.get("/api/v1/admin/rail").json(), admin.get("/api/v1/admin/disputes").json()
    held, records = admin.get("/api/v1/admin/reviews/held").json(), admin.get("/api/v1/admin/reviews/onchain").json()
    led = admin.get("/api/v1/ledger").json()
    check("Operator views answer", all(isinstance(x, list) for x in (queue, disputes, held, records)),
          f"rail queue {len(queue)} · disputes {len(disputes)} · held reviews {len(held)} · on-chain records {len(records)} · "
          f"ledger: {len(led.get('providers') or [])} providers, {len(led.get('settlements') or [])} settlements")
    print(f"     · pay-to {'custodial: refunds and payouts go out by themselves' if hsp['treasury_custodial'] else 'not custodial: the operator moves sales to the treasury (funded) and refunds by hand'}")

    # ------------------------------------------------------------------ 8
    step("8. An on-chain review record, read from HashKey Chain testnet")
    from hspkit.attestation import REVIEW_NETWORKS
    from hspkit.auto_pay import ChainView
    if fc.C.mode == "offline":
        node = fc.S()["chain"]
        resolver = "0x" + "4e" * 20
        node.resolver, node.reviews[fc.ONCHAIN_SELLER.lower()] = resolver, (2, 450)
        view, explorer = ChainView("https://node.test", transport=node.transport), None
    else:
        dep = json.loads((fc.ROOT / "contracts" / "deployments" / "hashkey-testnet.json").read_text(encoding="utf-8"))
        resolver = dep["resolver"]
        view = ChainView(os.environ.get("REVIEW_ATTEST_RPC") or REVIEW_NETWORKS["hashkey-testnet"]["rpc"], timeout=20)
        explorer = f"https://testnet-explorer.hskchain.net/address/{resolver}"
    rec = asyncio.run(view.review_record(resolver, fc.ONCHAIN_SELLER))
    check(f"ReviewResolver {resolver}: seller {fc.ONCHAIN_SELLER}", rec is not None and rec[0] >= 1,
          (f"{rec[0]} reviews, average {rec[1]}" if rec else "could not be read") + (f" · {explorer}" if explorer else ""))
    rv = sysinfo["reviews"]
    print(f"     · recording new reviews on chain: {'on (' + str(rv.get('network')) + ')' if rv.get('onchain') else 'off on this service (no attester key)'}")


if __name__ == "__main__":
    sys.exit(main())
