"""Orders that are never paid, refused or abandoned must not clog the rail: the sweep closes dead orders and cannot
be pinned to old ones (a paid order nobody collected is still found and refunded), orders the Spend Guard refused
before signing do not count against the open-order cap, and a paid call whose retry times out is reported
unconfirmed with an id that ``collect`` takes, also for ``wait`` calls."""
import asyncio
from datetime import timedelta
from decimal import Decimal

from conftest import login, self_pay, usdc
from hspkit.mandate import new_wallet
from hspkit.util import iso, now

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
STATE: dict = {}


def ago(minutes: float) -> str:
    return iso(now() - timedelta(minutes=minutes))


def order(x: int) -> dict:
    r = STATE["buyer"].post(f"/api/v1/agents/{STATE['echo']}/hsp-order", json={"input": {"x": x}, "payer": STATE["payer"]})
    assert r.status_code == 402, r.text
    return r.json()


def age(inv: str, created_min: float, *, expired: bool = True) -> None:
    """Move an order back in time: created ``created_min`` minutes ago, its 30-minute window counted from then."""
    db = STATE["market"].db
    db.execute("UPDATE invocations SET created_at = ?, status = ? WHERE id = ?",
               (ago(created_min), "expired" if expired else "payment_required", inv))
    db.execute("UPDATE mcp_orders SET created_at = ?, expires_at = ? WHERE invocation_id = ?",
               (ago(created_min), ago(created_min - 30), inv))


def queries() -> int:
    return len([c for c in STATE["hsp"].calls if c == "query_payment"])


def sweep() -> list:
    return asyncio.run(STATE["market"].sweep_unredeemed(900))


def test_setup(stack):
    base = stack["market"].url
    STATE.update(market=stack["app"].state.market, hsp=stack["hsp"], buyer=login(base, "buyer", "buyer1234"),
                 demo=login(base), provider=login(base, "provider", "provider1234"))
    r = STATE["provider"].post("/api/v1/agents", json={"kind": "python", "name": "Sweep Echo", "category": "Test",
                                                       "code": CODE, "pricing": {"model": "per_call", "price": "0.50"},
                                                       "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    STATE["key"], STATE["payer"] = new_wallet()


def test_dead_orders_are_closed_and_never_asked_again(stack):
    dead = []
    for i in range(52):
        dead.append(order(i)["invocation_id"])
        age(dead[-1], 180)  # three hours: past its window and past any signature's lifetime
    sweep()
    sweep()  # at most 50 a round
    db = STATE["market"].db
    marks = ",".join("?" * len(dead))
    assert db.scalar(f"SELECT COUNT(*) FROM mcp_orders WHERE status = 'expired' AND invocation_id IN ({marks})",
                     dead) == 52
    assert db.scalar(f"SELECT COUNT(*) FROM invocations WHERE status = 'expired' AND id IN ({marks})", dead) == 52
    before = queries()
    assert sweep() == [] and queries() == before  # closed: HSP is not asked about them any more


def test_a_paid_order_behind_many_open_ones_is_still_refunded(stack):
    # 52 unpaid orders still inside the late-payment window (a signature could still land): they stay open
    waiting = []
    for i in range(52):
        waiting.append(order(1000 + i)["invocation_id"])
        age(waiting[-1], 40)
    flow = order(2000)
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    age(flow["invocation_id"], 20, expired=False)  # paid, and nobody came for the result
    before = usdc(stack, STATE["payer"])
    done: list = []
    for _ in range(2):  # least recently asked first: two rounds reach it whatever the older orders are
        done += sweep()
    mine = [d for d in done if d["invocation_id"] == flow["invocation_id"]]
    assert mine and mine[0]["refund"]["status"] == "executed", done
    assert STATE["market"].invocation(flow["invocation_id"])["status"] == "refunded"
    assert usdc(stack, STATE["payer"]) == before + Decimal("0.55")
    db = STATE["market"].db
    marks = ",".join("?" * len(waiting))
    assert db.scalar(f"SELECT COUNT(*) FROM mcp_orders WHERE status = 'open' AND invocation_id IN ({marks})",
                     waiting) == 52  # still payable for a while


def test_orders_the_guard_refused_do_not_lock_the_account(stack):
    demo = STATE["demo"]
    call = {"agent_id": "web-search", "input": {"query": "cap"}, "wait": True}
    assert demo.put("/api/v1/me/policy", json={"max_per_tx_usd": "0.0001"}).status_code == 200
    for _ in range(7):  # more than the cap of 5 open orders: each is refused before anything is signed
        res = demo.post("/api/v1/me/calls", json=call).json()
        assert res["status"] == "blocked" and res["invocation_id"], res
    assert demo.post("/api/v1/me/guard/policy/reset").status_code == 200
    for _ in range(6):  # the client's own price cap: the guard is never asked
        res = demo.post("/api/v1/me/calls", json={**call, "max_price_usd": "0.0001"}).json()
        assert res["status"] == "price_exceeded" and res["invocation_id"], res
    res = demo.post("/api/v1/me/calls", json=call).json()
    assert res["status"] == "succeeded", res  # not "too_many_open_orders"
    # the cap still holds for orders that someone may pay: a self-custody buyer's unpaid ones
    rail, uid = stack["app"].state.mcp_rail, STATE["market"].db.one(
        "SELECT id FROM users WHERE username = 'buyer'")["id"]
    assert rail.open_orders(uid) == 0  # (the older ones above are expired)
    made = []
    while True:
        r = STATE["buyer"].post(f"/api/v1/agents/{STATE['echo']}/hsp-order",
                                json={"input": {"x": 3000 + len(made)}, "payer": STATE["payer"]})
        if r.status_code != 402:
            break
        made.append(r.json()["invocation_id"])
        assert len(made) < 20
    assert r.status_code == 429 and r.json()["error"] == "too_many_open_orders" and len(made) == 5
    for inv in made:
        age(inv, 200)


def test_a_paid_retry_that_times_out_is_unconfirmed_and_collectable(stack):
    market, calls = STATE["market"], stack["app"].state.calls
    original = market._execute

    async def slow(*a, **kw):  # the seller's agent takes longer than the paid retry waits
        await asyncio.sleep(4)
        return await original(*a, **kw)

    old = calls.payment_timeout, calls.redeem_wait
    market._execute = slow
    calls.payment_timeout, calls.redeem_wait = 2.0, 0.5
    submitted = len(stack["hsp"].submitted)
    try:
        job = STATE["demo"].post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "slow"},
                                                            "wait": True}).json()
    finally:
        calls.payment_timeout, calls.redeem_wait = old
    try:
        assert job["status"] == "payment_unconfirmed", job  # not "error": the money has moved
        assert job["id"] and job["invocation_id"] and "Do not pay again" in job["error"]
        done = STATE["demo"].post(f"/api/v1/me/calls/{job['id']}/collect").json()  # a wait call has a job id too
        assert done["status"] == "succeeded" and done["result"] and done["receipt"]["tx_hash"], done
        assert len(stack["hsp"].submitted) == submitted + 1  # paid once
    finally:
        market._execute = original
