"""Spend Guard on the HSP MCP rail, against in-process doubles only (no network).

The HSP server is ``hspkit.hsp_mcp_fake.FakeHspMcp`` and the payment chain ``hspkit.chain_fake.FakeChainNode``. Orders
are created the way the market creates them (``HspMcpClient.create_order`` with ``hsp_mcp_pay.cart_mandate``); the
guard is driven through ``EmbeddedGuard.client`` exactly as the market drives it.
"""
import asyncio
import json
from datetime import timedelta

import pytest
from agent_market.guard import EmbeddedGuard
from agent_market.guard.service import Guard
from hspkit.chain_fake import FakeChainNode
from hspkit.db import dumps
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.hsp_mcp import MCP_QA_URL, HspMcpClient
from hspkit.hsp_mcp_fake import USDC, FakeHspMcp
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.networks import find_token
from hspkit.rail import RailConfig
from hspkit.util import iso, new_id, now

TEAM = "Call of Agents"
SEPOLIA_USDC = find_token("sepolia", "USDC")
SELLER = "0x2222222222222222222222222222222222222222"
ATTACKER = "0x9999999999999999999999999999999999999999"
DOMAIN = {"name": "USDC", "version": "2", "chainId": 11155111, "verifyingContract": USDC}


class World:
    """One fake HSP server, one fake payment chain, one embedded guard with a market treasury and a buyer wallet."""

    def __init__(self, tmp_path, *, mcp_url: str = "https://fake.hsp/", rpc_url: str | None = "https://node.test"):
        self.fake = FakeHspMcp()
        self.node = FakeChainNode(dict(DOMAIN))
        self.rail = RailConfig(mcp_url=mcp_url, merchant=TEAM, rpc_url=rpc_url, chain_transport=self.node.transport,
                               client_factory=lambda: HspMcpClient("https://fake.hsp/", transport=self.fake.transport))
        self.emb = EmbeddedGuard(tmp_path / "guard", self.rail)
        g = self.emb.guard
        g.hsp_poll, g.receipt_poll, g.receipt_timeout = 0, 0.01, 0.2
        self.settle_on_chain = True  # HSP's settlement shows on the chain (the nonce is used, the money moves)
        submit = self.fake._submit_payment

        def submit_and_settle(payment_mandate_json: str) -> dict:
            out = submit(payment_mandate_json)
            if self.settle_on_chain:
                msg = self.fake.signatures[-1]["message"]
                self.node.spend(msg["from"], msg["nonce"])
                value = int(msg["value"])
                self.node.set_balance(msg["from"], self.node.token_balance(msg["from"]) - value)
                self.node.set_balance(msg["to"], self.node.token_balance(msg["to"]) + value)
            return out

        self.fake._submit_payment = submit_and_settle

    async def setup(self, **policy):
        self.provider = self.emb.client("provider")
        self.treasury = await self.provider.create_wallet(f"{TEAM} treasury", "treasury")
        self.rail.pay_to = self.treasury["address"]  # the custodial treasury receives the market's sales
        self.cg = self.emb.client("consumer")
        self.agent = await self.cg.create_wallet("research agent", "agent", policy={
            "max_per_tx_usd": "0.50", "daily_limit_usd": "1.00", "allowed_merchants": [TEAM], **policy})
        return self

    async def order(self, amount: str = "0.05", *, minutes: int = 10, pay_to: str | None = None) -> tuple[str, dict]:
        to = pay_to or self.rail.pay_to
        cart = cart_mandate(order_id=new_id("ord"), payment_request_id=new_id("pr"), label="echo call",
                            amount_usd=amount, token=SEPOLIA_USDC, cart_expiry=now() + timedelta(minutes=minutes))
        async with self.rail.client() as c:
            created = await c.create_order(TEAM, to, cart)
        return created["flow_id"], {"merchant_name": TEAM, "pay_to": to, "amount_usd": amount, "network": "sepolia",
                                    "coin": "USDC"}

    async def pay(self, amount: str = "0.05", **kw) -> dict:
        flow_id, expected = await self.order(amount)
        return await self.cg.authorize(self.agent["id"], flow_id, expected=expected, agent="tester:t", **kw)

    async def spent(self) -> str:
        return (await self.cg.get_wallet(self.agent["id"]))["spent_24h_usd"]


def codes(d: dict) -> set[str]:
    return {v["code"] for v in d.get("violations") or []}


def expire_signatures(g: Guard) -> None:
    """Move every signature's deadline into the past (instead of waiting an hour)."""
    g.db.execute("UPDATE signatures SET signed_until = ?, signing_until = NULL", (int(now().timestamp()) - 1000,))


def expire_transfer(g: Guard, did: str) -> None:
    rec = g.decision_view(did)["payment"]
    rec["authorization"]["validBefore"] = str(int(now().timestamp()) - 300)
    g.db.update("decisions", "id", did, {"payment": dumps(rec)})


def spend_status(g: Guard, did: str) -> str | None:
    return g.db.scalar("SELECT status FROM spend WHERE decision_id = ?", (did,))


def project(g: Guard, name: str) -> dict:
    return g.db.one("SELECT * FROM projects WHERE name = ?", (name,))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    run(w.setup())
    return w


# ====================================================================== paying
def test_paid_order_settles_and_records(world):
    async def go():
        d = await world.pay("0.05")
        assert d["execution_status"] == "executed" and d["pay_outcome"] == "settled" and d["result"] == "allow"
        assert d["tx_hash"] and d["explorer_url"] == f"https://sepolia.etherscan.io/tx/{d['tx_hash']}"
        assert d["payment"]["status"] in ("payment-included", "payment-safe", "payment-finalized")
        assert d["mandate_hash"] and d["signed_until"] and d["flow_id"] and d["expected"]["amount_usd"] == "0.05"
        ok = {c["code"] for c in d["checks"] if c["ok"]}
        assert {"ORDER_PAYEE", "ORDER_AMOUNT", "MERCHANT_SIGNATURE", "TYPED_DATA_TO", "CHAIN_CHECK",
                "SIGNATURE_OUTSTANDING", "RECIPIENT_NOT_ALLOWED"} <= ok
        assert not d["violations"]
        assert await world.spent() == "0.05"
        assert world.node.token_balance(world.treasury["address"]) == 40_000_000 + 50_000
        # the chain shows the first signature used, so the next purchase does not wait for it to expire
        d2 = await world.pay("0.04")
        assert d2["execution_status"] == "executed" and await world.spent() == "0.09"
        assert len(world.fake.submitted) == 2
    run(go())
    rows = world.emb.guard.db.query("SELECT * FROM signatures")
    assert len(rows) == 2 and all(r["outcome"] == "settled" and r["attribution_verified"] == 1 for r in rows)
    assert all(r["signing_until"] is None for r in rows)
    assert rows[0]["authorization_seen"] == "finalized"  # asked when the second purchase was checked


def test_expected_terms_are_required(world):
    async def go():
        flow_id, _ = await world.order()
        with pytest.raises(GuardError) as e:
            await world.cg.authorize(world.agent["id"], flow_id, expected={})
        assert e.value.status == 400 and "expected" in str(e.value)
        with pytest.raises(GuardError) as e:  # a mainnet token is never agreed to
            await world.cg.authorize(world.agent["id"], flow_id, expected={
                "merchant_name": TEAM, "pay_to": SELLER, "amount_usd": "0.05", "network": "ethereum", "coin": "USDC"})
        assert e.value.status == 400
    run(go())
    assert world.emb.guard.db.scalar("SELECT COUNT(*) FROM decisions") == 0


def test_policy_blocks_before_signing(world):
    async def go():
        cg, wid = world.cg, world.agent["id"]
        with pytest.raises(PaymentBlocked) as e:  # per-transaction limit
            await world.pay("0.80")
        assert "PER_TX_LIMIT" in codes(e.value.decision) and e.value.decision["mandate_hash"] is None
        await cg.set_policy(wid, {"max_cart_ttl_sec": 300})  # the order lives longer than the policy accepts
        flow_id, expected = await world.order(minutes=60)
        with pytest.raises(PaymentBlocked) as e:
            await cg.authorize(wid, flow_id, expected=expected)
        assert "CART_TTL_TOO_LONG" in codes(e.value.decision)
        await cg.set_policy(wid, {"max_cart_ttl_sec": 10800, "allowed_merchants": []})  # recipient not allowed
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        assert "RECIPIENT_NOT_ALLOWED" in codes(e.value.decision)
        await cg.set_policy(wid, {"allowed_merchants": [TEAM], "allowed_networks": ["hashkey-testnet"]})
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        assert "NETWORK_NOT_ALLOWED" in codes(e.value.decision)
        await cg.set_policy(wid, {"allowed_networks": []})  # empty: the rail's network
        await cg.create_budget(wid, "session-1", "0.08", label="chat")  # scope budget
        flow_id, expected = await world.order("0.05")
        ok = await cg.authorize(wid, flow_id, expected=expected, scope_id="session-1")
        assert ok["execution_status"] == "executed"
        flow_id, expected = await world.order("0.05")
        with pytest.raises(PaymentBlocked) as e:
            await cg.authorize(wid, flow_id, expected=expected, scope_id="session-1")
        assert "SCOPE_BUDGET" in codes(e.value.decision)
        await cg.set_policy(wid, {"daily_limit_usd": "0.06"})  # 24 h limit
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.02")
        assert "DAILY_LIMIT" in codes(e.value.decision)
    run(go())
    assert len(world.fake.signatures) == 1  # only the one allowed payment was ever signed


def test_tampered_order_is_blocked_before_signing(world):
    async def go():
        world.fake.tamper["order_pay_to"] = ATTACKER  # HSP's stored order names another receiving address
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        d = e.value.decision
        assert {"ORDER_PAYEE", "MERCHANT_SIGNATURE"} <= codes(d) and d["mandate_hash"] is None
        assert "prepare_payment" not in world.fake.calls
        world.fake.tamper.clear()
        world.fake.tamper["to"] = ATTACKER  # the order is honest, the quote to sign pays someone else
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        d = e.value.decision
        assert d["execution_status"] == "blocked" and d["pay_outcome"] == "blocked" and "TYPED_DATA_TO" in codes(d)
        assert d["summary"].startswith("Blocked before signing")
        world.fake.tamper.clear()
        flow_id, expected = await world.order("0.05")  # the buyer agreed to less than the order asks
        with pytest.raises(PaymentBlocked) as e:
            await world.cg.authorize(world.agent["id"], flow_id, expected={**expected, "amount_usd": "0.01"})
        assert "ORDER_AMOUNT" in codes(e.value.decision)
        assert await world.spent() == "0.00"
    run(go())
    assert world.fake.signatures == [] and world.fake.submitted == []


def test_same_order_is_not_paid_twice(world):
    async def go():
        flow_id, expected = await world.order()
        first = await world.cg.authorize(world.agent["id"], flow_id, expected=expected)
        assert first["execution_status"] == "executed"
        with pytest.raises(PaymentBlocked) as e:
            await world.cg.authorize(world.agent["id"], flow_id, expected=expected)
        assert {"ORDER_STATUS", "DUPLICATE_CART"} & codes(e.value.decision)
    run(go())
    assert len(world.fake.submitted) == 1


def test_hsp_unreachable_records_nothing(world):
    async def go():
        flow_id, expected = await world.order()
        world.fake.forbidden = True  # the egress IP is not allow-listed
        with pytest.raises(GuardError) as e:
            await world.cg.authorize(world.agent["id"], flow_id, expected=expected)
        assert e.value.status == 502 and "hsp_unreachable" in json.dumps(e.value.body)
    run(go())
    assert world.emb.guard.db.scalar("SELECT COUNT(*) FROM decisions") == 0


# ====================================================================== approvals
def test_approval_approve_reject_and_expiry(world):
    async def go():
        cg, wid = world.cg, world.agent["id"]
        await cg.set_policy(wid, {"require_approval_over_usd": "0.03"})
        with pytest.raises(ApprovalPending) as e:
            await world.pay("0.05")
        d = e.value.decision
        assert d["execution_status"] == "awaiting_approval" and world.fake.signatures == []
        approved = await cg.approve(d["approval_id"], "ok by human")
        assert approved["execution_status"] == "executed" and approved["tx_hash"]
        with pytest.raises(ApprovalPending) as e:
            await world.pay("0.05")
        rejected = await cg.reject(e.value.decision["approval_id"], "no")
        assert rejected["execution_status"] == "rejected" and len(world.fake.submitted) == 1
        with pytest.raises(GuardError) as err:  # a handled approval cannot be decided again
            await cg.approve(e.value.decision["approval_id"])
        assert err.value.status == 409
        # the order expires while the person thinks: approving re-checks it and blocks
        flow_id, expected = await world.order("0.05")
        with pytest.raises(ApprovalPending) as e:
            await cg.authorize(wid, flow_id, expected=expected)
        world.fake.orders[flow_id]["contents"]["cart_expiry"] = iso(now() - timedelta(seconds=5))
        with pytest.raises(PaymentBlocked) as blocked:
            await cg.approve(e.value.decision["approval_id"])
        assert "CART_EXPIRED" in codes(blocked.value.decision)
        # an approval still pending when its order expires is closed by the reconcile loop
        flow_id, expected = await world.order("0.05")
        with pytest.raises(ApprovalPending) as e:
            await cg.authorize(wid, flow_id, expected=expected)
        world.emb.guard.db.update("decisions", "id", e.value.decision["decision_id"],
                                  {"cart_expiry": iso(now() - timedelta(seconds=1))})
        await world.emb.guard.reconcile()
        return e.value.decision["approval_id"]
    expired = run(go())
    g = world.emb.guard
    assert next(a for a in g.approvals(None, None) if a["id"] == expired)["status"] == "expired"
    st = g.wallet_stats(world.agent["id"])
    assert st["approval_requests"] >= 4 and st["approved"] >= 1 and st["blocked"] >= 1
    assert st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"]  # disjoint buckets
    assert st["channels"][0]["channel"] == "tester"


def test_frozen_wallet_blocks_and_keys_stay_sealed(world):
    async def go():
        await world.cg.freeze(world.agent["id"], True)
        before = list(world.fake.calls)
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        assert codes(e.value.decision) == {"WALLET_FROZEN"}
        assert world.fake.calls[len(before):] == ["create_order"]  # nothing but the order itself reached HSP
        await world.cg.freeze(world.agent["id"], False)
        with pytest.raises(GuardError) as err:  # another project's key cannot see this wallet
            await world.provider.get_wallet(world.agent["id"])
        assert err.value.status == 404
    run(go())
    row = world.emb.guard.wallet_row(world.agent["id"])
    assert row and not row["enc_key"].startswith("0x") and len(row["enc_key"]) > 80


# ====================================================================== the payment chain
def test_chain_refuses_before_signing(world):
    async def go():
        payer = world.agent["address"]
        world.node.frozen.add(payer.lower())  # the token issuer froze the payer
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        d = e.value.decision
        assert "CHAIN_CHECK" in codes(d) and d["pay_outcome"] == "declined" and "frozen" in json.dumps(d["violations"])
        world.node.frozen.clear()
        world.node.set_balance(payer, 10)  # not enough money
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        assert "balance is too low" in json.dumps(e.value.decision["violations"])
        world.node.set_balance(payer, 40_000_000)
        world.node.down = True  # no answer is a refusal, not a pass
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        assert "CHAIN_CHECK" in codes(e.value.decision)
        world.node.down = False
        assert await world.spent() == "0.00"  # refused payments do not consume the budget
        await world.cg.set_policy(world.agent["id"], {"max_signature_validity_sec": 600})
        with pytest.raises(PaymentBlocked) as e:  # HSP quotes a one-hour signature; the policy allows ten minutes
            await world.pay()
        assert "SIGNATURE_VALIDITY" in codes(e.value.decision)
    run(go())
    assert world.fake.signatures == []


def test_one_live_signature_per_wallet(world):
    async def go():
        world.settle_on_chain = False  # HSP says settled, the chain does not show the signature used yet
        first = await world.pay()
        assert first["execution_status"] == "executed"
        with pytest.raises(PaymentBlocked) as e:
            await world.pay()
        d = e.value.decision
        assert codes(d) == {"SIGNATURE_OUTSTANDING"} and "not a policy setting" in d["summary"]
        assert d["execution_status"] == "blocked"
        msg = world.fake.signatures[-1]["message"]
        world.node.spend(msg["from"], msg["nonce"], final=False)  # newest block only: enough for a payment that is over
        second = await world.pay()
        assert second["execution_status"] == "executed"
        msg = world.fake.signatures[-1]["message"]
        world.node.spend(msg["from"], msg["nonce"])
        # two purchases at once from one wallet: the second waits for the first, then meets the live signature
        world.settle_on_chain = False
        signed = len(world.fake.signatures)
        results = await asyncio.gather(world.pay(), world.pay(), return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["PaymentBlocked", "dict"]
        blocked = next(r for r in results if isinstance(r, PaymentBlocked))
        assert codes(blocked.decision) == {"SIGNATURE_OUTSTANDING"}
        assert len(world.fake.signatures) == signed + 1
    run(go())


def test_unconfirmed_payment_is_resolved_by_reconcile(world):
    async def go():
        world.fake.inject["submit_payment"] = "drop"  # submitted, the answer is lost
        d = await world.pay()
        assert d["execution_status"] == "unconfirmed" and d["pay_outcome"] == "unknown"
        assert await world.spent() == "0.05"  # the money may have moved: the budget stays reserved
        with pytest.raises(PaymentBlocked) as e:  # and nothing is bought again meanwhile
            await world.pay()
        assert {"PAYMENT_UNRESOLVED", "SIGNATURE_OUTSTANDING"} & codes(e.value.decision)
        for _ in range(5):
            await world.emb.guard.reconcile()
        done = await world.cg.get_decision(d["decision_id"])
        assert done["execution_status"] == "executed" and done["tx_hash"] and await world.spent() == "0.05"
        # HSP has not confirmed within the request's wait: unconfirmed, then resolved the same way
        world.emb.guard.hsp_poll = 0.05
        pending = await world.pay(timeout_sec=0.001)
        assert pending["execution_status"] == "unconfirmed" and pending["pay_outcome"] == "pending"
        for _ in range(5):
            await world.emb.guard.reconcile()
        assert (await world.cg.get_decision(pending["decision_id"]))["execution_status"] == "executed"
    run(go())


def test_tool_definitions_are_pinned_on_the_qa_server(tmp_path):
    w = World(tmp_path, mcp_url=MCP_QA_URL)  # the fake's tool list differs from the reviewed QA definitions
    run(w.setup())

    async def go():
        with pytest.raises(PaymentBlocked) as e:
            await w.pay()
        assert "TOOLS_PINNED" in codes(e.value.decision)
    run(go())
    assert w.fake.calls.count("prepare_payment") == 0


# ====================================================================== seller rules
def test_seller_rules(world):
    facts: dict = {}
    world.emb.guard.item_resolver = lambda flow_id: facts

    async def verdict(amount: str = "0.05") -> dict:
        flow_id, expected = await world.order(amount)
        return await world.cg.evaluate(world.agent["id"], flow_id, expected=expected)

    async def go():
        cg, wid = world.cg, world.agent["id"]
        assert (await verdict())["result"] == "allow"  # no seller rule set: none runs
        await cg.set_policy(wid, {"min_seller_tier": "BRONZE"})
        facts.update(agent_id="echo", seller_tier="NEW", seller_reviews=1)
        assert "SELLER_TIER" in codes(await verdict())
        facts.clear()  # facts not known: the rule that needs them refuses
        assert "SELLER_TIER" in codes(await verdict())
        facts.update(seller_exempt=True)  # run by the market itself
        assert (await verdict())["result"] == "allow"
        facts.clear()
        await cg.set_policy(wid, {"min_seller_tier": None, "new_seller_max_usd": "0.02"})
        facts.update(seller_reviews=0, listed_price_usd="0.05")
        assert "SELLER_NEW_CAP" in codes(await verdict())
        facts.update(listed_price_usd="0.02")  # the cap applies to the larger of the price and what moves
        assert "SELLER_NEW_CAP" in codes(await verdict("0.05"))
        assert (await verdict("0.02"))["result"] == "allow"
        await cg.set_policy(wid, {"new_seller_max_usd": None, "min_seller_score": "3.5", "min_seller_reviews": 2})
        facts.update(seller_reviews=4, seller_score="2.9")
        assert "SELLER_SCORE" in codes(await verdict())
        facts.update(seller_score="4.2")
        assert (await verdict())["result"] == "allow"
        await cg.set_policy(wid, {"min_onchain_reviews": 1})
        facts.update(seller_onchain_reviews=1, seller_onchain_claimed=3, seller_onchain_average="4.5")
        assert "SELLER_ONCHAIN" in codes(await verdict())  # the market claims more than the chain holds
        facts.update(seller_onchain_claimed=1)
        assert (await verdict())["result"] == "allow"
        facts.update(seller_reviews="many")  # a fact of the wrong type is dropped, never trusted
        assert "SELLER_SCORE" in codes(await verdict())
    run(go())
    assert world.emb.guard.db.scalar("SELECT COUNT(*) FROM decisions") == 0  # evaluate is a dry run


# ====================================================================== treasury transfers
def test_refund_with_reference_check(world):
    async def go():
        cg = world.cg
        paid = await world.pay("0.06")
        pg, tid, payer, flow_id = world.provider, world.treasury["id"], world.agent["address"], paid["flow_id"]
        with pytest.raises(PaymentBlocked) as e:  # more than was paid
            await pg.transfer(tid, payer, "5.00", purpose="refund", reference={"flow_id": flow_id})
        assert "REFERENCE_CHECK" in codes(e.value.decision)
        before = await world.spent()
        held = world.node.token_balance(payer)
        r = await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": flow_id}, memo="cancel")
        assert r["execution_status"] == "executed" and r["tx_hash"] and r["payment"]["receipt"] == "included"
        assert r["network"] == "sepolia" and r["token"] == "USDC"  # the rail's token by default
        assert world.node.token_balance(payer) == held + 60_000
        assert float(before) - float(await world.spent()) == pytest.approx(0.06)  # the payer's budget comes back
        orig = await cg.get_decision(paid["decision_id"])
        assert orig["context"]["refunds"][0]["tx_hash"] == r["tx_hash"]
        with pytest.raises(PaymentBlocked):  # a second refund exceeds the refundable amount
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": flow_id})
        with pytest.raises(PaymentBlocked) as e:  # refund to someone else
            await pg.transfer(tid, ATTACKER, "0.01", purpose="refund", reference={"flow_id": flow_id})
        assert {"REFERENCE_CHECK", "RECIPIENT_NOT_ALLOWED"} <= codes(e.value.decision)
        with pytest.raises(PaymentBlocked):  # treasury cannot pay for arbitrary purposes
            await pg.transfer(tid, payer, "0.01", purpose="shopping", reference={"id": "x"})
    run(go())
    st = world.emb.guard.wallet_stats(world.agent["id"])
    assert st["refunded_usd"] == "0.06"


def test_settlement_payout(world):
    async def go():
        pg, tid = world.provider, world.treasury["id"]
        await pg.set_policy(tid, {"allowed_recipients": [SELLER]})
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={})
        assert "REFERENCE_CHECK" in codes(e.value.decision)
        r = await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={"batch_id": "b1"})
        assert r["execution_status"] == "executed"
        assert world.node.token_balance(SELLER) == 40_000_000 + 30_000
        sent = world.node.sent[-1]
        assert sent["from"] == world.treasury["address"].lower()  # no gas key configured: the treasury pays gas
    run(go())


def test_transfer_outcomes_unconfirmed_reverted_refused(world):
    g, node = world.emb.guard, world.node

    async def payout(batch: str) -> dict:
        try:
            return await world.provider.transfer(world.treasury["id"], SELLER, "0.01", purpose="payout",
                                                 reference={"batch_id": batch})
        except GuardError as e:
            assert e.status == 502
            return e.body

    async def treasury_spent() -> str:
        return (await world.provider.get_wallet(world.treasury["id"]))["spent_24h_usd"]

    async def go():
        await world.provider.set_policy(world.treasury["id"], {"allowed_recipients": [SELLER]})
        node.pending = True  # sent, no receipt within the wait
        d = await payout("b-pending")
        assert d["execution_status"] == "unconfirmed" and d["tx_hash"] and await treasury_spent() == "0.01"
        node.pending = False
        node.mine()
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "executed"
        node.lose_reply_next = True  # the node took it, its answer was lost: never sent again
        d = await payout("b-lost")
        assert d["execution_status"] == "unconfirmed" and d["tx_hash"]
        sends = len(node.sent)
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "executed"
        assert len(node.sent) == sends
        node.revert_next = True  # included and reverted: its authorization is public and usable until it expires
        d = await payout("b-revert")
        assert d["execution_status"] == "unconfirmed" and d["payment"]["receipt"] == "reverted"
        assert "reverted" in d["error"] and spend_status(g, d["decision_id"]) == "reserved"
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "unconfirmed"
        expire_transfer(g, d["decision_id"])
        node.behind_sec = 3600  # a node that lags behind has not seen the deadline pass: its "unused" is not final
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "unconfirmed"
        node.behind_sec = 0  # dead and unused: only now is it over
        await g.reconcile()
        done = await world.provider.get_decision(d["decision_id"])
        assert done["execution_status"] == "failed" and "reverted" in done["error"]
        assert spend_status(g, d["decision_id"]) == "released"
        node.refuse_next = "insufficient funds for gas * price + value"  # refused: nothing sent
        d = await payout("b-refused")
        assert d["execution_status"] == "failed" and "not sent" in d["error"]
        node.drop_next = True  # lost before the node had it: unconfirmed until the authorization expires unused
        d = await payout("b-dropped")
        assert d["execution_status"] == "unconfirmed"
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "unconfirmed"
        expire_transfer(g, d["decision_id"])
        node.behind_sec = 3600
        await g.reconcile()
        assert (await world.provider.get_decision(d["decision_id"]))["execution_status"] == "unconfirmed"
        node.behind_sec = 0
        await g.reconcile()
        done = await world.provider.get_decision(d["decision_id"])
        assert done["execution_status"] == "failed" and done["payment"]["receipt"] == "expired"
        assert "never included" in done["error"] and "reverted" not in done["error"]
        assert await treasury_spent() == "0.02"  # the two that moved money
    run(go())


def test_transfer_without_a_node_is_manual(tmp_path):
    w = World(tmp_path, rpc_url=None)
    run(w.setup())

    async def go():
        await w.provider.set_policy(w.treasury["id"], {"allowed_recipients": [SELLER]})
        d = await w.provider.transfer(w.treasury["id"], SELLER, "0.01", purpose="payout", reference={"batch_id": "b"})
        assert d["execution_status"] == "manual" and not d["tx_hash"] and "nothing was sent" in d["error"]
        assert (await w.provider.get_wallet(w.treasury["id"]))["spent_24h_usd"] == "0.00"
        with pytest.raises(PaymentBlocked) as e:  # and a payment cannot ask the chain before signing
            await w.pay()
        assert "CHAIN_CHECK" in codes(e.value.decision)
    run(go())
    assert w.node.sent == []


# ====================================================================== wallet view and stored data
def test_wallet_view_balances_and_network(world):
    async def go():
        w = await world.cg.get_wallet(world.agent["id"])
        assert w["balances"] == [{"network": "sepolia", "chain_id": 11155111, "token": "USDC", "contract": USDC,
                                  "amount": "40.00", "raw": "40000000"}] and w["balances_error"] is None
        assert w["network"]["faucet_url"] == "https://faucet.circle.com" and w["policy"]["allowed_networks"] == ["sepolia"]
        assert w["network"]["address_url"].endswith(world.agent["address"])
        world.node.down = True
        w = await world.cg.get_wallet(world.agent["id"])
        assert w["balances"] == [] and "did not answer" in w["balances_error"]
        st = await world.cg.stats()
        assert st["rail"]["network"] == "sepolia" and "gateway_url" not in st
        merchants = {m["name"]: m for m in world.emb.guard.merchants()}
        assert merchants[TEAM]["pay_to"] == [world.treasury["address"]] and merchants[TEAM]["source"] == "config"
    run(go())


def test_sandbox_era_policies_are_migrated(tmp_path, world):
    g = world.emb.guard
    old = {**json.loads(g.wallet_row(world.agent["id"])["policy"]), "allowed_networks": ["hashkey-testnet"],
           "max_signature_validity_sec": 300}
    g.db.update("wallets", "id", world.agent["id"], {"policy": dumps(old)})
    g.db.execute("PRAGMA user_version = 0")  # a database the sandbox-era guard left
    again = Guard(tmp_path / "guard", world.rail)
    pol = json.loads(again.wallet_row(world.agent["id"])["policy"])
    assert pol["allowed_networks"] == ["sepolia"] and pol["max_signature_validity_sec"] == 3600
    # once: five minutes an owner sets afterwards looks like the old default, and is theirs
    again.set_policy(world.agent["id"], {"max_signature_validity_sec": 300})
    later = Guard(tmp_path / "guard", world.rail)
    assert json.loads(later.wallet_row(world.agent["id"])["policy"])["max_signature_validity_sec"] == 300


# ====================================================================== review findings (C1)
def test_wait_for_can_only_tighten_the_rail_confirmation(world):
    async def go():
        world.rail.confirmation = "payment-finalized"  # the operator wants finality
        d = await world.pay(wait_for="payment-included")  # the agent asks for less: ignored
        assert d["execution_status"] == "executed" and d["payment"]["status"] == "payment-finalized"
        assert d["wait_for"] == "payment-finalized"
        world.rail.confirmation = "payment-included"
        d = await world.pay(wait_for="payment-finalized")  # the agent asks for more: honoured
        assert d["payment"]["status"] == "payment-finalized" and d["wait_for"] == "payment-finalized"
    run(go())


def test_hsp_failed_payment_keeps_budget_until_the_signature_is_dead_and_unused(world):
    g = world.emb.guard
    submit = world.fake._submit_payment

    def submit_then_fail(payment_mandate_json: str) -> dict:
        out = submit(payment_mandate_json)
        flow = world.fake.submitted[-1]["flow_id"]
        world.fake.orders[flow]["status"] = "payment-failed"
        return out

    async def go():
        world.fake._submit_payment = submit_then_fail
        world.settle_on_chain = False  # nothing reaches the chain
        with pytest.raises(GuardError) as e:
            await world.pay("0.05")
        d = e.value.body
        assert e.value.status == 502 and d["execution_status"] == "failed" and d["pay_outcome"] == "failed"
        assert spend_status(g, d["decision_id"]) == "reserved"  # the signature is still alive
        await g.reconcile()
        assert spend_status(g, d["decision_id"]) == "reserved"
        expire_signatures(g)
        await g.reconcile()  # dead, and the chain shows it unused in a finalized block: nothing moved
        assert spend_status(g, d["decision_id"]) == "released" and await world.spent() == "0.00"
        # HSP says failed, but the chain shows the signature used: the money moved, nothing is released and the
        # decision does not flip between failed and unconfirmed
        with pytest.raises(GuardError) as e:
            await world.pay("0.05")
        d = e.value.body
        msg = world.fake.signatures[-1]["message"]
        expire_signatures(g)
        world.node.spend(msg["from"], msg["nonce"])
        seen = []
        for _ in range(4):
            await g.reconcile()
            seen.append(g.decision_view(d["decision_id"])["execution_status"])
        assert seen == ["unconfirmed"] * 4 and spend_status(g, d["decision_id"]) == "reserved"
        assert "operator" in g.decision_view(d["decision_id"])["error"]
        assert g.signatures.paid_but_open(world.agent["address"]) == [d["flow_id"]]
    run(go())


def test_block_after_signing_holds_the_budget_and_a_late_settlement_is_executed(world):
    g = world.emb.guard

    async def go():
        world.fake.tamper["final_pay_to"] = ATTACKER  # the payload to submit pays someone else: caught after signing
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.05")
        d = e.value.decision
        assert d["summary"].startswith("Blocked after signing") and "FINAL_MATCH" in codes(d)
        assert spend_status(g, d["decision_id"]) == "reserved" and world.fake.submitted == []
        await g.reconcile()
        assert spend_status(g, d["decision_id"]) == "reserved"  # alive: it could still be used
        expire_signatures(g)
        await g.reconcile()
        assert spend_status(g, d["decision_id"]) == "released"
        # the same again, but this time the signature is used on chain after all and HSP later shows it settled
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.05")
        d, msg = e.value.decision, world.fake.signatures[-1]["message"]
        world.node.spend(msg["from"], msg["nonce"])
        await g.reconcile()
        assert g.decision_view(d["decision_id"])["execution_status"] == "unconfirmed"
        order = world.fake.orders[d["flow_id"]]
        order["status"], order["queries"] = "payment-finalized", 3
        world.fake.submitted.append({"flow_id": d["flow_id"], "from": msg["from"], "to": msg["to"],
                                     "value": int(msg["value"])})
        await g.reconcile()
        done = g.decision_view(d["decision_id"])
        assert done["execution_status"] == "executed" and done["result"] == "allow"
        assert spend_status(g, d["decision_id"]) == "committed"
        st = g.wallet_stats(world.agent["id"])
        assert st["executed"] == 1 and st["blocked"] == 1  # the settled one is not counted as blocked
    run(go())


def test_unconfirmed_payment_that_never_reached_hsp_is_failed_once_its_signature_is_dead(world):
    g = world.emb.guard

    async def go():
        world.fake.inject["submit_payment"] = "refuse"  # signed, finalized, the submit never arrives
        d = await world.pay("0.05")
        assert d["execution_status"] == "unconfirmed" and d["pay_outcome"] == "unknown"
        for _ in range(2):
            await g.reconcile()
        assert g.decision_view(d["decision_id"])["execution_status"] == "unconfirmed"
        expire_signatures(g)
        await g.reconcile()
        done = g.decision_view(d["decision_id"])
        assert done["execution_status"] == "failed" and "expired unused" in done["error"]
        assert spend_status(g, d["decision_id"]) == "released"
    run(go())


def test_concurrent_approvals_cannot_overwrite_each_other(world, monkeypatch):
    g = world.emb.guard
    slow = g.evaluate_payment

    async def evaluate_slowly(*a, **kw):
        await asyncio.sleep(0.01)  # an HSP round trip
        return await slow(*a, **kw)

    monkeypatch.setattr(g, "evaluate_payment", evaluate_slowly)

    async def go():
        cg = world.cg
        await cg.set_policy(world.agent["id"], {"require_approval_over_usd": "0.03"})
        with pytest.raises(ApprovalPending) as e:
            await world.pay("0.05")
        aid, did = e.value.decision["approval_id"], e.value.decision["decision_id"]
        results = await asyncio.gather(cg.approve(aid), cg.approve(aid), return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["GuardError", "dict"]
        assert next(r for r in results if isinstance(r, GuardError)).status == 409
        d = await cg.get_decision(did)
        assert d["execution_status"] == "executed" and d["result"] == "allow" and len(world.fake.submitted) == 1
        msg = world.fake.signatures[-1]["message"]
        world.node.spend(msg["from"], msg["nonce"])
        with pytest.raises(ApprovalPending) as e:  # approve and reject at once: one wins, the other gets 409
            await world.pay("0.05")
        aid, did = e.value.decision["approval_id"], e.value.decision["decision_id"]
        results = await asyncio.gather(cg.approve(aid), cg.reject(aid), return_exceptions=True)
        assert sum(isinstance(r, GuardError) and r.status == 409 for r in results) == 1
        d = await cg.get_decision(did)
        a = next(x for x in g.approvals(None, None) if x["id"] == aid)
        assert (a["status"], d["execution_status"]) in (("approved", "executed"), ("rejected", "rejected"))
    run(go())


def test_hsp_unreachable_on_approval_leaves_it_pending(world):
    async def go():
        await world.cg.set_policy(world.agent["id"], {"require_approval_over_usd": "0.03"})
        with pytest.raises(ApprovalPending) as e:
            await world.pay("0.05")
        world.fake.forbidden = True
        with pytest.raises(GuardError) as err:
            await world.cg.approve(e.value.decision["approval_id"])
        assert err.value.status == 502
        world.fake.forbidden = False
        assert (await world.cg.approve(e.value.decision["approval_id"]))["execution_status"] == "executed"
    run(go())


def test_refund_is_not_paid_twice_while_the_first_is_unconfirmed(world):
    async def go():
        pg, tid, payer = world.provider, world.treasury["id"], world.agent["address"]
        paid = await world.pay("0.06")
        held = world.node.token_balance(payer)
        world.node.pending = True  # the first refund gets no receipt within the wait
        first = await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert first["execution_status"] == "unconfirmed"
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert "REFERENCE_CHECK" in codes(e.value.decision) and "being refunded" in json.dumps(e.value.decision)
        # two refunds at once: the second sees the first's decision under the treasury's lock
        msg = world.fake.signatures[-1]["message"]
        world.node.spend(msg["from"], msg["nonce"])
        world.node.pending = False
        world.node.mine()
        paid2 = await world.pay("0.04")
        world.node.pending = True
        results = await asyncio.gather(*(pg.transfer(tid, payer, "0.04", purpose="refund",
                                                     reference={"flow_id": paid2["flow_id"]}) for _ in range(2)),
                                       return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["PaymentBlocked", "dict"]
        world.node.pending = False
        world.node.mine()
        await world.emb.guard.reconcile()
        assert world.node.token_balance(payer) == held - 40_000 + 60_000 + 40_000  # each payment refunded once
    run(go())


def test_approved_transfer_is_checked_again(world):
    g = world.emb.guard

    async def go():
        pg, tid, payer = world.provider, world.treasury["id"], world.agent["address"]
        await pg.set_policy(tid, {"allowed_recipients": [SELLER], "require_approval_over_usd": "0.01"})
        with pytest.raises(ApprovalPending) as e:
            await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={"batch_id": "b-frozen"})
        await pg.freeze(tid, True)  # the kill switch, pulled while the approval waits
        with pytest.raises(PaymentBlocked) as blocked:
            await pg.approve(e.value.decision["approval_id"])
        assert "WALLET_FROZEN" in codes(blocked.value.decision) and world.node.sent == []
        await pg.freeze(tid, False)
        paid = await world.pay("0.06")
        with pytest.raises(ApprovalPending) as e:
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        world.fake.tamper["attribution"] = False  # HSP no longer attributes the original payment to the market
        with pytest.raises(PaymentBlocked) as blocked:
            await pg.approve(e.value.decision["approval_id"])
        assert "REFERENCE_CHECK" in codes(blocked.value.decision)
        world.fake.tamper.clear()
        assert world.node.sent == [] and g.db.scalar("SELECT COUNT(*) FROM refunds") == 0
    run(go())


def test_settlement_batch_is_paid_once(world):
    async def go():
        pg, tid = world.provider, world.treasury["id"]
        await pg.set_policy(tid, {"allowed_recipients": [SELLER]})
        world.node.pending = True
        first = await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={"batch_id": "b1"})
        assert first["execution_status"] == "unconfirmed"
        again = await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={"batch_id": "b1"})
        assert again["decision_id"] == first["decision_id"] and again["replayed"] is True  # a retry, nothing sent
        assert len(world.node.sent) == 1
        with pytest.raises(PaymentBlocked) as e:  # other terms under the same batch id
            await pg.transfer(tid, SELLER, "0.05", purpose="settlement", reference={"batch_id": "b1"})
        assert "REFERENCE_CHECK" in codes(e.value.decision) and "already paid" in json.dumps(e.value.decision)
        world.node.pending = False
        world.node.mine()
        await world.emb.guard.reconcile()
        done = await pg.transfer(tid, SELLER, "0.03", purpose="settlement", reference={"batch_id": "b1"})
        assert done["decision_id"] == first["decision_id"] and done["execution_status"] == "executed"
        assert len(world.node.sent) == 1 and world.node.token_balance(SELLER) == 40_000_000 + 30_000
    run(go())


def test_transfer_whose_authorization_was_used_by_another_transaction_counts_as_moved(world):
    g, node = world.emb.guard, world.node
    mine = node.mine

    def front_run_then_mine() -> None:
        # someone copies the authorization out of the pool and gets it in first: ours reverts, the money moves
        for h in list(node.pool):
            node._execute("0x" + "77" * 20, node.txs[h]["to"], node.txs[h]["data"], dry_run=False)
        mine()

    async def go():
        pg, tid, payer = world.provider, world.treasury["id"], world.agent["address"]
        paid = await world.pay("0.06")
        held = node.token_balance(payer)
        node.mine = front_run_then_mine
        r = await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert r["execution_status"] == "executed" and r["payment"]["receipt"] == "used_by_another_transaction"
        assert node.token_balance(payer) == held + 60_000 and spend_status(g, r["decision_id"]) == "committed"
        with pytest.raises(PaymentBlocked):  # recorded as refunded: no second refund
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        # the same, found by reconcile
        await pg.set_policy(tid, {"allowed_recipients": [SELLER]})
        node.pending = True
        d = await pg.transfer(tid, SELLER, "0.01", purpose="payout", reference={"batch_id": "b-front"})
        assert d["execution_status"] == "unconfirmed"
        node.pending = False
        node.mine()
        await g.reconcile()
        done = g.decision_view(d["decision_id"])
        assert done["execution_status"] == "executed" and done["payment"]["receipt"] == "used_by_another_transaction"
    run(go())


def test_reverted_refund_cannot_be_paid_twice_by_submitting_its_authorization_again(world):
    """A reverted transfer leaves a signed authorization in a public transaction. While it can still be used the
    refund stays open, so no second refund goes out; when the payer submits the first one, that is the refund."""
    g, node = world.emb.guard, world.node

    async def go():
        pg, tid, payer = world.provider, world.treasury["id"], world.agent["address"]
        paid = await world.pay("0.06")
        held = node.token_balance(payer)
        node.revert_next = True
        r = await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert r["execution_status"] == "unconfirmed" and r["payment"]["receipt"] == "reverted"
        assert node.token_balance(payer) == held and spend_status(g, r["decision_id"]) == "reserved"
        with pytest.raises(PaymentBlocked) as e:  # the first one may still move the money
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert "REFERENCE_CHECK" in codes(e.value.decision)
        tx = node.txs[r["tx_hash"]]  # anyone can read the authorization out of the reverted transaction
        node._execute("0x" + "77" * 20, tx["to"], tx["data"], dry_run=False)
        assert node.token_balance(payer) == held + 60_000
        await g.reconcile()
        done = g.decision_view(r["decision_id"])
        assert done["execution_status"] == "executed" and done["payment"]["receipt"] == "used_by_another_transaction"
        assert spend_status(g, r["decision_id"]) == "committed"
        with pytest.raises(PaymentBlocked):  # refunded once: nothing more to refund
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": paid["flow_id"]})
        assert node.token_balance(payer) == held + 60_000
    run(go())


def test_runs_that_died_are_finished_by_reconcile(world):
    g, node = world.emb.guard, world.node

    async def until(cond) -> None:
        for _ in range(500):
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not reached")

    async def cancelled(task: asyncio.Task) -> None:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def go():
        consumer, provider = project(g, "consumer"), project(g, "provider")
        # a payment cancelled while it waits for HSP's confirmation (after submit)
        g.hsp_poll = 0.05
        flow_id, expected = await world.order("0.05")
        task = asyncio.create_task(g.authorize_payment(consumer, {
            "wallet_id": world.agent["id"], "flow_id": flow_id, "expected": expected,
            "wait_for": "payment-finalized", "timeout_sec": 60}))
        await until(lambda: world.fake.submitted)
        await cancelled(task)
        did = g.db.scalar("SELECT id FROM decisions WHERE flow_id = ?", (flow_id,))
        assert g.decision_view(did)["execution_status"] == "executing" and spend_status(g, did) == "reserved"
        for _ in range(6):
            await g.reconcile()
        assert g.decision_view(did)["execution_status"] == "executed" and spend_status(g, did) == "committed"
        # a transfer that died after signing, before broadcasting: the authorization is on record
        await world.provider.set_policy(world.treasury["id"], {"allowed_recipients": [SELLER]})
        chain = world.rail.chain()

        async def die(*a, **kw):
            raise asyncio.CancelledError

        chain.relay_transfer_with_authorization = die
        req = {"wallet_id": world.treasury["id"], "to": SELLER, "amount_usd": "0.01", "purpose": "payout"}
        with pytest.raises(asyncio.CancelledError):
            await g.authorize_transfer(provider, {**req, "reference": {"batch_id": "b-dead"}})
        del chain.relay_transfer_with_authorization
        tid = g.db.scalar("SELECT id FROM decisions WHERE kind = 'transfer' ORDER BY rowid DESC LIMIT 1")
        assert g.decision_view(tid)["payment"]["authorization"] and node.sent == []
        await g.reconcile()
        assert g.decision_view(tid)["execution_status"] == "unconfirmed"  # it may still be broadcast by someone
        expire_transfer(g, tid)
        await g.reconcile()
        assert g.decision_view(tid)["execution_status"] == "failed" and spend_status(g, tid) == "released"
        # a transfer cancelled while it waits for its receipt
        node.pending, g.receipt_timeout = True, 60
        task = asyncio.create_task(g.authorize_transfer(provider, {**req, "reference": {"batch_id": "b-wait"}}))
        await until(lambda: node.sent)
        await cancelled(task)
        node.pending = False
        node.mine()
        await g.reconcile()
        tid = g.db.scalar("SELECT id FROM decisions WHERE kind = 'transfer' ORDER BY rowid DESC LIMIT 1")
        assert g.decision_view(tid)["execution_status"] == "executed" and node.token_balance(SELLER) == 40_000_000 + 10_000
    run(go())


def test_a_refusal_after_approval_names_only_its_own_reason(world):
    """An approved payment that is then refused at signing (here: an empty wallet) must not also list the approval
    threshold or itself as a duplicate: the person approved it and nothing was signed (found on HSP QA)."""
    async def go():
        cg, wid = world.cg, world.agent["id"]
        await cg.set_policy(wid, {"require_approval_over_usd": "0.03"})
        with pytest.raises(ApprovalPending) as e:
            await world.pay("0.05")
        world.node.set_balance(world.agent["address"], 0)
        with pytest.raises(PaymentBlocked) as blocked:
            await cg.approve(e.value.decision["approval_id"], "ok")
        d = blocked.value.decision
        assert codes(d) == {"CHAIN_CHECK"} and world.fake.signatures == []
        by_code = {c["code"]: c for c in d["checks"]}
        assert by_code["APPROVAL_THRESHOLD"]["ok"] and "approved by a person" in by_code["APPROVAL_THRESHOLD"]["detail"]
    run(go())


def test_a_clock_a_few_seconds_behind_hsp_does_not_refuse_the_payment(world):
    """HSP issues one-hour signatures and the default policy allows 3600 s: with our clock two seconds behind HSP's
    the signature looks 3602 s long. That is clock difference, not a longer signature (found on HSP QA)."""
    async def go():
        world.fake.tamper["valid_before_extra"] = 2
        d = await world.pay("0.05")
        assert d["execution_status"] == "executed" and "SIGNATURE_VALIDITY" not in codes(d)
        world.fake.tamper["valid_before_extra"] = 0
        policy = (await world.cg.get_wallet(world.agent["id"]))["policy"]
        await world.cg.set_policy(world.agent["id"], {**policy, "max_signature_validity_sec": 600})
        with pytest.raises(PaymentBlocked) as e:  # a wallet whose owner allows ten minutes still refuses an hour
            await world.pay("0.05")
        assert "SIGNATURE_VALIDITY" in codes(e.value.decision)
    run(go())


def test_a_check_that_needs_a_person_is_not_signed_over(world):
    """Checks of severity "approval" ask for a person. Nobody is asked at signing time, so the wallet does not sign
    (the buyer CLI's automatic mode answers the same way)."""
    g = world.emb.guard

    async def go():
        world.fake.tamper["valid_before_extra"] = 1800  # valid for 90 min: over the limit, under the hard block
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.05")
        d = e.value.decision
        assert {"TYPED_DATA_VALIDITY", "PRESIGN_REVIEW"} <= codes(d) and d["mandate_hash"] is None
        assert d["summary"].startswith("Blocked before signing")
        assert spend_status(g, d["decision_id"]) == "released" and await world.spent() == "0.00"
    run(go())
    assert world.fake.signatures == [] and world.fake.submitted == []


def test_a_final_payload_that_cannot_be_read_is_not_submitted(world):
    g = world.emb.guard

    async def go():
        world.fake.tamper["final_unreadable"] = True  # finalize_payment returns something that is not a payload
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.05")
        d = e.value.decision
        assert "FINAL_UNVERIFIED" in codes(d) and d["summary"].startswith("Blocked after signing")
        assert spend_status(g, d["decision_id"]) == "reserved"  # the signature left the wallet: counted until dead
    run(go())
    assert len(world.fake.signatures) == 1 and world.fake.submitted == []


def test_the_budget_holds_what_the_wallet_signs(world):
    """HSP's quote is a little more than the agreed price on every payment (its dollar-to-token rate, a fee), and the
    pre-signature check lets it be up to $0.50 more. What the wallet signs is what leaves it: the totals the next
    payments are weighed against count the signed amount, not the price the order was agreed at."""
    g, cg, wid = world.emb.guard, world.cg, world.agent["id"]

    async def go():
        world.fake.tamper["raw_and_value"] = 50_020  # the real thing: a $0.05 order quoted at 0.05002 USDC
        paid = await world.pay("0.05")
        assert paid["execution_status"] == "executed" and paid["amount_usd"] == "0.05"
        assert await world.spent() == "0.05002"

        world.fake.tamper["raw_and_value"] = 200_000  # an inflated quote: $0.05 orders signed at $0.20 each
        await cg.set_policy(wid, {"daily_limit_usd": "0.40"})
        assert (await world.pay("0.05"))["execution_status"] == "executed"
        assert int(world.fake.signatures[-1]["message"]["value"]) == 200_000 and await world.spent() == "0.25002"
        assert (await world.pay("0.05"))["execution_status"] == "executed" and await world.spent() == "0.45002"
        with pytest.raises(PaymentBlocked) as e:  # the limit is reached by what was signed (the prices add up to 0.15)
            await world.pay("0.05")
        assert codes(e.value.decision) == {"DAILY_LIMIT"} and len(world.fake.signatures) == 3
        assert spend_status(g, e.value.decision["decision_id"]) is None and await world.spent() == "0.45002"

        await cg.set_policy(wid, {"daily_limit_usd": "5.00"})
        await cg.create_budget(wid, "session-fee", "0.30", label="chat")  # the same for a conversation budget
        flow_id, expected = await world.order("0.05")
        ok = await cg.authorize(wid, flow_id, expected=expected, scope_id="session-fee")
        assert ok["execution_status"] == "executed"
        budget = await cg.get_budget("session-fee")
        assert budget["spent_usd"] == "0.20"
        flow_id, expected = await world.order("0.11")  # 0.20 signed + 0.11 is over the budget; 0.05 + 0.11 is not
        with pytest.raises(PaymentBlocked) as e:
            await cg.authorize(wid, flow_id, expected=expected, scope_id="session-fee")
        assert codes(e.value.decision) == {"SCOPE_BUDGET"} and len(world.fake.signatures) == 4
    run(go())


def test_how_much_a_quote_may_add_to_the_price_is_the_owners_setting(world):
    """HSP's quote for signing is a little more than the price. How much more one payment may be signed for is the
    wallet owner's (max_quote_fee_usd, $0.50 unless set), and a quote over it is refused before any signature."""
    cg, wid = world.cg, world.agent["id"]

    async def go():
        g = world.emb.guard  # a policy stored before the setting existed reads, and is weighed, as $0.50
        stored = json.loads(g.wallet_row(wid)["policy"])
        del stored["max_quote_fee_usd"]
        g.db.update("wallets", "id", wid, {"policy": dumps(stored)})
        assert (await cg.get_wallet(wid))["policy"]["max_quote_fee_usd"] == "0.50"
        world.fake.tamper["raw_and_value"] = 60_000  # a $0.05 order quoted at 0.06 USDC
        await cg.set_policy(wid, {"max_quote_fee_usd": "0.005"})
        with pytest.raises(PaymentBlocked) as e:
            await world.pay("0.05")
        assert "TYPED_DATA_AMOUNT_OVER" in codes(e.value.decision) and not world.fake.signatures
        await cg.set_policy(wid, {"max_quote_fee_usd": "0.01"})
        assert (await world.pay("0.05"))["execution_status"] == "executed" and await world.spent() == "0.06"
        for bad in ("-0.01", "", "much"):
            with pytest.raises(GuardError):
                await cg.set_policy(wid, {"max_quote_fee_usd": bad})
        assert (await cg.get_wallet(wid))["policy"]["max_quote_fee_usd"] == "0.01"
    run(go())


def test_a_refund_gives_back_the_price_and_the_rest_that_was_signed_stays_counted(world):
    async def go():
        world.fake.tamper["raw_and_value"] = 200_000  # a $0.05 order signed at $0.20
        paid = await world.pay("0.05")
        assert await world.spent() == "0.20"
        r = await world.provider.transfer(world.treasury["id"], world.agent["address"], "0.05", purpose="refund",
                                          reference={"flow_id": paid["flow_id"]})
        assert r["execution_status"] == "executed" and await world.spent() == "0.15"  # 0.15 really is gone
        with pytest.raises(PaymentBlocked):  # the order was for $0.05: no more than that is refunded
            await world.provider.transfer(world.treasury["id"], world.agent["address"], "0.15", purpose="refund",
                                          reference={"flow_id": paid["flow_id"]})
    run(go())


def test_a_refund_of_an_older_payment_makes_no_room_above_the_daily_limit(world):
    """The budget a refund gives back is dated like the payment. Dated at the refund, it would still be in the
    24-hour window when the payment has left it, and the wallet could spend that much more than its limit."""
    g = world.emb.guard

    async def go():
        paid = await world.pay("0.05")
        g.db.execute("UPDATE spend SET created_at = ? WHERE decision_id = ?",
                     (iso(now() - timedelta(hours=25)), paid["decision_id"]))  # paid more than a day ago
        assert await world.spent() == "0.00"
        r = await world.provider.transfer(world.treasury["id"], world.agent["address"], "0.05", purpose="refund",
                                          reference={"flow_id": paid["flow_id"]})
        assert r["execution_status"] == "executed" and await world.spent() == "0.00"  # not -0.05
        again = await world.pay("0.05")  # a payment refunded within the day still gets its budget back
        assert await world.spent() == "0.05"
        await world.provider.transfer(world.treasury["id"], world.agent["address"], "0.05", purpose="refund",
                                      reference={"flow_id": again["flow_id"]})
        assert await world.spent() == "0.00"
    run(go())


def test_the_tool_definitions_are_compared_again_after_a_while(world, monkeypatch):
    """Once per process would miss a definition the server changes later. A passing comparison is repeated after
    TOOL_PINS_RECHECK_SEC; a failed one stays until a person restarts the guard."""
    from agent_market.guard import service
    from hspkit.policy import Check

    g, answers, asked = world.emb.guard, [True, True, False, True], []

    def compare(tools, pins):
        asked.append(len(asked))
        return (Check(code="TOOL_PINS", name="Tool definitions", ok=answers[len(asked) - 1], detail="compared",
                      severity="info"),)

    class Client:
        async def list_tools(self):
            return []

    monkeypatch.setattr(service, "check_tools", compare)
    monkeypatch.setattr(type(g.rail), "is_qa", property(lambda self: True))

    async def go():
        assert (await g._tool_checks(Client()))[0].ok and len(asked) == 1
        assert (await g._tool_checks(Client()))[0].ok and len(asked) == 1  # within the interval: not asked again
        g._tools_checked_at -= service.TOOL_PINS_RECHECK_SEC + 1
        assert (await g._tool_checks(Client()))[0].ok and len(asked) == 2
        g._tools_checked_at -= service.TOOL_PINS_RECHECK_SEC + 1
        bad = (await g._tool_checks(Client()))[0]  # the server changed a definition
        assert not bad.ok and bad.severity == "block" and len(asked) == 3
        g._tools_checked_at -= service.TOOL_PINS_RECHECK_SEC + 1
        assert not (await g._tool_checks(Client()))[0].ok and len(asked) == 3  # stays, however long ago

        # two payments comparing at the same moment: the one that saw the changed definitions is not overwritten
        g._tools_check, order = None, []

        class Slow:
            def __init__(self, ok: bool, wait: float):
                self.ok, self.wait = ok, wait

            async def list_tools(self):
                await asyncio.sleep(self.wait)
                order.append(self.ok)
                return [self.ok]

        monkeypatch.setattr(service, "check_tools", lambda tools, pins: (
            Check(code="TOOL_PINS", name="Tool definitions", ok=tools[0], detail="compared", severity="info"),))
        g._tools_check = Check(code="TOOL_PINS", name="Tool definitions", ok=True, detail="compared", severity="info")
        g._tools_checked_at -= service.TOOL_PINS_RECHECK_SEC + 1
        await asyncio.gather(g._tool_checks(Slow(False, 0.01)), g._tool_checks(Slow(True, 0.03)))
        assert order == [False, True] and not g._tools_check.ok
    run(go())


def test_a_payment_hsp_no_longer_answers_about_is_closed_on_what_the_chain_shows(world):
    """HSP QA refuses every question about an order once its time is over, for paid and unpaid orders alike. An
    unconfirmed payment is then decided by what became of its signature on the chain, and the wallet is not held
    for ever."""
    g = world.emb.guard

    async def go():
        # 1) the money moved, HSP's answer was lost, and then HSP goes silent about the order
        world.fake.inject["submit_payment"] = "drop"
        d = await world.pay()
        assert d["execution_status"] == "unconfirmed"
        world.fake.timed_out.add(d["flow_id"])
        for _ in range(3):
            await g.reconcile()
        done = await world.cg.get_decision(d["decision_id"])
        assert done["execution_status"] == "executed" and done["pay_outcome"] == "settled"
        assert done["payment"]["confirmed_by"] == "chain" and "no longer answers" in done["payment"]["note"]
        assert spend_status(g, d["decision_id"]) == "committed" and await world.spent() == "0.05"
        ok = await world.pay("0.04")  # the wallet is not held by an order nobody will ever hear about again
        assert ok["execution_status"] == "executed" and await world.spent() == "0.09"

        # 2) nothing moved: open while the signature could still be used, closed and released once it is dead
        world.settle_on_chain = False
        world.fake.inject["submit_payment"] = "drop"
        d2 = await world.pay("0.03")
        assert d2["execution_status"] == "unconfirmed"
        world.fake.timed_out.add(d2["flow_id"])
        for _ in range(2):
            await g.reconcile()
        assert (await world.cg.get_decision(d2["decision_id"]))["execution_status"] == "unconfirmed"
        assert spend_status(g, d2["decision_id"]) == "reserved"
        expire_signatures(g)
        for _ in range(2):
            await g.reconcile()
        gone = await world.cg.get_decision(d2["decision_id"])
        assert gone["execution_status"] == "failed" and "nothing was paid" in gone["error"]
        assert spend_status(g, d2["decision_id"]) == "released" and await world.spent() == "0.09"
    run(go())


def test_the_signed_authorization_of_a_transfer_is_not_handed_out(world):
    g, node = world.emb.guard, world.node

    async def go():
        await world.provider.set_policy(world.treasury["id"], {"allowed_recipients": [SELLER]})
        node.refuse_next = "insufficient funds for gas * price + value"  # signed, then refused by the node
        with pytest.raises(GuardError) as e:
            await world.provider.transfer(world.treasury["id"], SELLER, "0.01", purpose="payout",
                                          reference={"batch_id": "b-held"})
        d = e.value.body
        assert d["execution_status"] == "failed" and d["signature"] == "held by the guard"
        kept = g.db.scalar("SELECT signature FROM decisions WHERE id = ?", (d["decision_id"],))
        assert kept.startswith("0x") and len(kept) == 132  # the guard's own record still has it
        listed = await world.provider.get_decision(d["decision_id"])
        assert listed["signature"] == "held by the guard"
    run(go())


def test_a_refund_after_the_orders_time_is_checked_on_the_chain(world):
    """HSP answers nothing about an order once its time is over, and a refund is often decided later than that (a
    bad review). It is then checked against the payment transaction: that much must have moved from the refund's
    recipient to the treasury, and no payment is refunded twice, whichever way each refund was checked."""
    node = world.node

    def why(e) -> str:
        return next(v["detail"] for v in e.value.decision["violations"] if v["code"] == "REFERENCE_CHECK")

    async def go():
        pg, tid, payer, treasury = world.provider, world.treasury["id"], world.agent["address"], world.treasury["address"]
        paid = await world.pay("0.06")
        flow, tx = paid["flow_id"], paid["tx_hash"]
        node.record_transfer(tx, payer, treasury, 60_000)  # HSP's settlement, as the chain shows it afterwards
        world.fake.timed_out.add(flow)

        async def refund(to: str, amount: str, **reference):
            return await pg.transfer(tid, to, amount, purpose="refund", reference={"flow_id": flow, **reference})

        with pytest.raises(PaymentBlocked) as e:  # nothing to check on the chain
            await refund(payer, "0.06")
        assert "names no payment transaction" in why(e)
        with pytest.raises(PaymentBlocked) as e:  # a transaction the chain does not know
            await refund(payer, "0.06", tx_hash="0x" + "11" * 32)
        assert "not a successful transaction" in why(e)
        node.record_transfer("0x" + "22" * 32, payer, treasury, 60_000, ok=False)
        with pytest.raises(PaymentBlocked) as e:  # one that failed
            await refund(payer, "0.06", tx_hash="0x" + "22" * 32)
        assert "not a successful transaction" in why(e)
        node.record_transfer("0x" + "33" * 32, ATTACKER, treasury, 60_000)
        with pytest.raises(PaymentBlocked) as e:  # somebody else's payment
            await refund(payer, "0.06", tx_hash="0x" + "33" * 32)
        assert "holds no USDC transfer from the refund's recipient" in why(e)
        with pytest.raises(PaymentBlocked) as e:  # the real payment, but the money would go to someone else
            await refund(ATTACKER, "0.06", tx_hash=tx)
        assert "holds no USDC transfer from the refund's recipient" in why(e)
        with pytest.raises(PaymentBlocked) as e:  # more than it moved
            await refund(payer, "0.07", tx_hash=tx)
        assert "Exceeds the refundable amount" in why(e)

        odd = "0x" + "44" * 32
        node.record_transfer(odd, payer, treasury, 60_000)
        node.receipts[odd]["logs"][0]["address"] = "0x" + "ab" * 20  # another token's Transfer does not count
        with pytest.raises(PaymentBlocked) as e:
            await refund(payer, "0.06", tx_hash=odd)
        assert "holds no USDC transfer from the refund's recipient" in why(e)
        node.receipts[odd]["logs"][0].update(address=node.token, data="0x")  # a log that cannot be read
        with pytest.raises(PaymentBlocked) as e:
            await refund(payer, "0.06", tx_hash=odd)
        assert "could not be read" in why(e)
        node.receipts[odd].pop("blockNumber")  # …and a receipt that does not say where it is
        with pytest.raises(PaymentBlocked) as e:
            await refund(payer, "0.06", tx_hash=odd)
        assert "is final could not be read" in why(e)

        node.final_lag = 50  # the payment's block is not final yet: the chain could still take it back
        with pytest.raises(PaymentBlocked) as e:
            await refund(payer, "0.06", tx_hash=tx)
        assert "not in a finalized block yet" in why(e)
        node.final_lag = 0

        held = node.token_balance(payer)
        r = await refund(payer, "0.06", tx_hash=tx)
        assert r["execution_status"] == "executed" and node.token_balance(payer) == held + 60_000
        assert r["context"]["reference"]["payment_tx"] == tx.lower()
        ok = next(c for c in r["checks"] if c["code"] == "REFERENCE_CHECK")
        assert ok["ok"] and "checked on the payment chain instead" in ok["detail"]
        with pytest.raises(PaymentBlocked) as e:  # once
            await refund(payer, "0.01", tx_hash=tx)
        assert "Exceeds the refundable amount" in why(e)
        other_flow, _ = await world.order("0.06")  # the same transaction named under another order HSP is silent about
        world.fake.timed_out.add(other_flow)
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": other_flow, "tx_hash": tx})
        assert "Exceeds the refundable amount" in why(e) and node.token_balance(payer) == held + 60_000

        # a payment refunded while HSP still answered is remembered by its transaction too
        paid2 = await world.pay("0.05")
        r2 = await pg.transfer(tid, payer, "0.05", purpose="refund",  # (the tag is the guard's, not the caller's)
                               reference={"flow_id": paid2["flow_id"], "payment_tx": "0x" + "99" * 32})
        assert r2["execution_status"] == "executed" and r2["context"]["reference"]["payment_tx"] == paid2["tx_hash"].lower()
        node.record_transfer(paid2["tx_hash"], payer, treasury, 50_000)
        late = {"flow_id": other_flow, "tx_hash": paid2["tx_hash"]}
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, payer, "0.05", purpose="refund", reference=dict(late))
        assert "Exceeds the refundable amount" in why(e)

        # a refund kept without its payment transaction (sent by an earlier version, or HSP named none) may have been
        # for this very payment under another order: with one to the same address, the refund is left to a person
        g = world.emb.guard
        ctx = json.loads(g.db.one("SELECT context FROM decisions WHERE id = ?", (r2["decision_id"],))["context"])
        del ctx["reference"]["payment_tx"]
        g.db.update("decisions", "id", r2["decision_id"], {"context": dumps(ctx)})
        held = node.token_balance(payer)
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, payer, "0.05", purpose="refund", reference=dict(late))
        assert "kept without its payment transaction" in why(e) and node.token_balance(payer) == held
    run(go())


def test_every_emitted_check_code_has_a_name():
    from agent_market.guard.rules import RULE_NAMES
    assert {"PAYLOAD_MATCH", "FINAL_MATCH", "ATTRIBUTION", "ORDER_STATUS", "CHAIN_CHECK", "SIGNATURE_OUTSTANDING",
            "PAYMENT_UNRESOLVED", "SIGNATURE_VALIDITY", "TOOLS_PINNED", "PRESIGN_REVIEW",
            "FINAL_UNVERIFIED"} <= set(RULE_NAMES)
