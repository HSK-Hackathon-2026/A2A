"""Money the market sends itself, on the payment chain (here: the fake Sepolia node, which checks every
``transferWithAuthorization`` the way FiatToken does).

The market's receiving address is its custodial treasury, so a refund (failed run) and a seller payout are EIP-3009
authorizations signed with the treasury key and broadcast by the Spend Guard. A transfer counts as done only once its
receipt is seen; one whose receipt has not come is never sent again and is finished when the chain shows it; one that
reverted stays open while its authorization (public in the reverted transaction) can still be used, and only once
that has expired unused did it move nothing: then it is left to the operator (refund) or owed again (payout).
"""
import asyncio
import time
from decimal import Decimal

from conftest import login, usdc
from hspkit.chain import SEL_TRANSFER_WITH_AUTHORIZATION, decode_transfer_with_authorization
from hspkit.db import dumps
from hspkit.hsp_mcp_fake import USDC

STATE: dict = {}
CODE = "def run(input):\n    if input.get('fail'):\n        raise ValueError('boom')\n    return {'ok': True}\n"


def relayed(node, tx_hash: str) -> dict:
    t = node.txs[tx_hash]
    assert t["to"] == USDC.lower() and t["data"][:4] == SEL_TRANSFER_WITH_AUTHORIZATION
    return decode_transfer_with_authorization(t["data"])


def until(pred, timeout: float = 15.0):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.2)
    raise AssertionError("condition not reached")


def expire_authorization(stack, decision_id: str) -> None:
    """Move a treasury transfer's ``validBefore`` into the past (instead of waiting fifteen minutes)."""
    g = stack["app"].state.guard.guard
    rec = g.decision_view(decision_id)["payment"]
    rec["authorization"]["validBefore"] = str(int(time.time()) - 300)
    g.db.update("decisions", "id", decision_id, {"payment": dumps(rec)})


def failing_call(x: int) -> dict:
    res = STATE["demo"].post("/api/v1/me/calls", json={"agent_id": STATE["aid"], "input": {"fail": True, "x": x},
                                                       "wait": True}).json()
    assert res["status"] == "agent_failed", res
    return res


def test_paid_call_refund_and_settlement_move_usdc_on_the_payment_chain(stack):
    node, base = stack["chain"], stack["market"].url
    demo, admin = login(base), login(base, "admin", "admin1234")
    prov = login(base, "provider", "provider1234")
    STATE.update(demo=demo, admin=admin, market=stack["app"].state.market)
    wallet = demo.get("/api/v1/auth/me").json()["user"]["wallet_address"]
    treasury = demo.get("/api/v1/system").json()["hsp"]["treasury"]
    STATE["wallet"], STATE["treasury"] = wallet, treasury
    start = usdc(stack, wallet)

    # 1) paid call: HSP settles the payer's authorization wallet → treasury (the fakes move the USDC)
    ok = demo.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "on-chain"}, "wait": True}).json()
    assert ok["status"] == "succeeded", ok
    assert usdc(stack, wallet) == start - Decimal("0.011")

    # 2) the seller's code fails → the treasury refunds the payer with its own transferWithAuthorization
    reg = prov.post("/api/v1/agents", json={"kind": "python", "name": "On-chain Fail", "category": "Test",
                                            "pricing": {"model": "per_call", "price": "0.02"}, "code": CODE,
                                            "sample_input": {"x": 1}})
    assert reg.status_code == 201, reg.text
    STATE["aid"] = reg.json()["agent"]["id"]
    fail = failing_call(1)
    assert fail["refund"]["status"] == "executed" and fail["refund"]["explorer_url"].endswith(fail["refund"]["tx_hash"])
    refund = relayed(node, fail["refund"]["tx_hash"])
    assert refund["from"].lower() == treasury.lower() and refund["to"].lower() == wallet.lower()
    assert refund["value"] == 22_000 and node.receipts[fail["refund"]["tx_hash"]]["status"] == "0x1"
    assert usdc(stack, wallet) == start - Decimal("0.011")  # only the successful call is spent

    # 3) the operator settles providers: treasury → payout addresses, on chain
    res = admin.post("/api/v1/settlements/run").json()
    labs = next(s for s in res if s["provider_name"] == "Market Labs")
    assert labs["status"] == "executed" and labs["mode"] == "manual"
    payout = relayed(node, labs["tx_hash"])
    assert payout["from"].lower() == treasury.lower() and payout["value"] == 10_000
    assert node.token_balance(payout["to"]) == node.balance + 10_000


def test_a_refund_without_a_receipt_is_never_sent_twice_and_finishes_when_the_chain_shows_it(stack):
    node, market = stack["chain"], STATE["market"]
    node.pending = True  # accepted, not mined: no receipt within the guard's wait
    try:
        fail = failing_call(2)
    finally:
        node.pending = False
    assert fail["refund"]["status"] == "unconfirmed" and fail["refund"]["tx_hash"] in node.pool
    sent = len(node.sent)
    assert asyncio.run(market.reconcile_refunds()) == 0  # still out: nothing changes, nothing is sent again
    assert market.invocation(fail["invocation_id"])["status"] == "failed" and len(node.sent) == sent
    node.mine()

    def refunded():
        asyncio.run(market.reconcile_refunds())  # the guard's reconcile reads the receipt; ours reads the guard
        return market.invocation(fail["invocation_id"])["status"] == "refunded"

    until(refunded)
    inv = market.invocation(fail["invocation_id"])
    assert inv["refund"]["status"] == "executed" and inv["refund"]["tx_hash"] == fail["refund"]["tx_hash"]
    assert len(node.sent) == sent


def test_a_settlement_without_a_receipt_stays_settling_until_the_chain_shows_it(stack):
    node, market, admin = stack["chain"], STATE["market"], STATE["admin"]
    ok = STATE["demo"].post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "later"},
                                                      "wait": True}).json()
    assert ok["status"] == "succeeded"
    node.pending = True
    try:
        res = admin.post("/api/v1/settlements/run").json()
    finally:
        node.pending = False
    labs = next(s for s in res if s["provider_name"] == "Market Labs")
    assert labs["status"] == "unconfirmed" and labs["tx_hash"] in node.pool
    entry = market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (ok["invocation_id"],))
    assert entry["status"] == "settling"
    sent = len(node.sent)
    admin.post("/api/v1/settlements/run")  # not paid again while its transaction is out
    assert len(node.sent) == sent
    node.mine()

    def settled():
        admin.post("/api/v1/settlements/run")
        return market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (ok["invocation_id"],))["status"] == "settled"

    until(settled)
    st = market.db.one("SELECT * FROM settlements WHERE id = ?", (labs["id"],))
    assert st["status"] == "executed" and st["tx_hash"] == labs["tx_hash"] and len(node.sent) == sent


def test_a_refund_being_sent_or_unanswered_is_not_the_operators_yet(stack):
    """While the automatic refund of a failed call is on its way the call already says "failed". Its refund says
    "sending" from the same write, and "unknown" when the guard gave no answer: neither can be marked as sent by
    hand (that click, plus the transfer the guard may still send, would refund twice)."""
    from hspkit.guard_client import GuardError

    market, admin = STATE["market"], STATE["admin"]
    seen: dict = {}
    refund_call = market.refund_call

    async def watch(order, **kw):
        seen.update(market.invocation(order["invocation_id"]))  # the row as the operator would see it meanwhile
        return await refund_call(order, **kw)

    market.refund_call = watch
    try:
        fail = failing_call(5)
    finally:
        market.refund_call = refund_call
    assert seen["status"] == "failed" and seen["refund"]["status"] == "sending"
    assert fail["refund"]["status"] == "executed"

    refund = market.rt.refund

    async def silent(*a, **kw):
        raise GuardError("the guard did not answer", 0, None)

    market.rt.refund = silent
    try:
        lost = failing_call(6)
    finally:
        market.rt.refund = refund
    assert lost["refund"]["status"] == "unknown"
    early = admin.post(f"/api/v1/admin/rail/{lost['invocation_id']}/refunded", json={"tx_hash": "0x" + "ef" * 32})
    assert early.status_code == 409 and early.json()["error"] == "not_a_manual_refund"


def test_a_reverted_transfer_stays_open_until_its_authorization_is_dead(stack):
    """The reverted transaction carries the signed authorization: until it expires anyone can submit it again. A
    refund by hand or a second payout before then could pay twice, so neither is possible until it is dead."""
    node, market, admin = stack["chain"], STATE["market"], STATE["admin"]
    before = usdc(stack, STATE["wallet"])
    node.revert_next = True
    fail = failing_call(3)
    assert fail["refund"]["status"] == "unconfirmed" and "reverted" in fail["refund"]["error"]
    assert usdc(stack, STATE["wallet"]) == before - Decimal("0.022")  # paid, not refunded
    early = admin.post(f"/api/v1/admin/rail/{fail['invocation_id']}/refunded", json={"tx_hash": "0x" + "ab" * 32})
    assert early.status_code == 409  # not the operator's yet: the first refund may still arrive
    expire_authorization(stack, fail["refund"]["decision_id"])

    def manual():
        asyncio.run(market.reconcile_refunds())  # the guard's reconcile closes it; ours reads the guard
        return (market.invocation(fail["invocation_id"])["refund"] or {}).get("status") == "manual"

    until(manual)
    assert "nothing moved" in market.invocation(fail["invocation_id"])["refund"]["error"]
    queue = [r["invocation_id"] for r in admin.get("/api/v1/admin/rail").json()]
    assert fail["invocation_id"] in queue  # now the operator refunds this one by hand

    ok = STATE["demo"].post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "revert"},
                                                      "wait": True}).json()
    node.revert_next = True
    res = admin.post("/api/v1/settlements/run").json()
    labs = next(s for s in res if s["provider_name"] == "Market Labs")
    assert labs["status"] == "unconfirmed"
    entry = market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (ok["invocation_id"],))
    assert entry["status"] == "settling"
    sent = len(node.sent)
    admin.post("/api/v1/settlements/run")  # not paid again while the first payout's authorization can be used
    assert len(node.sent) == sent
    expire_authorization(stack, labs["decision_id"])

    def paid_again():
        res = admin.post("/api/v1/settlements/run").json()
        return next((s for s in res if s["provider_name"] == "Market Labs" and s["status"] == "executed"), None)

    until(paid_again)  # dead and unused: owed again, and the next run pays it
    assert len(node.sent) == sent + 1
    entry = market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (ok["invocation_id"],))
    assert entry["status"] == "settled"
