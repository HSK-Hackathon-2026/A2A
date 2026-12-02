"""scripts/a2a-buy.py: what the buyer writes down when it orders, and what it later holds a review ticket against.

The seller address comes from the order note (what this buyer was shown when it bought), the settlement transaction
and the amount from the wallet's own payment record. Neither is the market's word at review time.

The second half is the --json contract scripts/a2a-agent.py reads: one JSON object on the last line of stdout, the
text for people on stderr, and the same exit codes as without it. The market is an in-process fake, and so is
scripts/hsp-mcp-pay.py.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "a2a-buy.py"
PAYER, OTHER = "0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82", "0x" + "7e" * 20
SELLER, TX = "0x0eF24Cae179D646c17046059f15E9193bb7E2633", "0x" + "ab" * 32


@pytest.fixture
def buy(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("a2a_buy_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PURCHASES", tmp_path / "purchases")
    monkeypatch.setattr(mod, "PAYMENTS", tmp_path / "payments")
    (tmp_path / "payments").mkdir()
    return mod


def args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"invocation": "inv_1", "seller": None, "payment_tx": None, "payment_chain": None,
                                 "paid_usd": None, **kw})


def order(invocation: str = "inv_1", flow: str = "flow-1") -> dict:
    return {"invocation_id": invocation, "flow_id": flow, "amount_usd": "0.011"}


def paid(buy, flow: str = "flow-1", **change) -> None:
    record = {"outcome": "settled", "payer": PAYER, "chain_id": 11155111,
              "payment": {"tx_signature": TX, "chain": "eip155:11155111", "usd_pay_amount": "0.011", "usd_amount": "0.011"}}
    record.update({k: v for k, v in change.items() if k != "payment"})
    record["payment"].update(change.get("payment", {}))
    (buy.PAYMENTS / f"{flow}.json").write_text(json.dumps(record))


def test_a_purchase_is_known_from_the_order_note_and_the_wallets_payment_record(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy)
    assert buy.bought(args(), PAYER) == {"seller": SELLER, "payment_tx": TX, "payment_chain_id": 11155111, "paid_usd": "0.011"}


def test_an_order_note_is_never_written_over(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)  # the same order seen again: nothing changes
    with pytest.raises(SystemExit):  # the market hands out an invocation id this buyer already used, for another seller
        buy.note_purchase(order(), "other-agent", OTHER, PAYER)
    assert buy.bought(args(), PAYER)["seller"] == SELLER


def test_one_payment_is_not_taken_for_two_purchases(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    with pytest.raises(SystemExit):  # a new order that points at the flow of an earlier purchase
        buy.note_purchase(order(invocation="inv_2"), "sign-explainer", SELLER, PAYER)
    assert not (buy.PURCHASES / "inv_2.json").exists()


def test_records_of_another_wallet_or_an_unfinished_payment_are_not_used(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy, payer=OTHER)
    assert buy.bought(args(), PAYER) == {"seller": SELLER}  # the payment record is another wallet's
    paid(buy, outcome="pending")
    assert buy.bought(args(), PAYER) == {"seller": SELLER}  # not settled: no transaction to point a review at
    paid(buy)
    assert buy.bought(args(), OTHER) == {}  # asked as a wallet that did not make this purchase


def test_the_settlement_chain_is_the_one_hsp_named_and_the_wallets_note_must_agree(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy, chain_id=None)  # an older record without the wallet's own note of the chain
    assert buy.bought(args(), PAYER)["payment_chain_id"] == 11155111
    paid(buy, chain_id=1)  # the two disagree: no chain id, so the review is not signed
    assert "payment_chain_id" not in buy.bought(args(), PAYER)
    paid(buy, payment={"chain": "sepolia"})
    assert "payment_chain_id" not in buy.bought(args(), PAYER)


def test_a_purchase_without_records_needs_every_fact_from_the_caller(buy):
    assert buy.bought(args(), PAYER) == {}
    assert buy.bought(args(invocation="../../etc/passwd"), PAYER) == {}  # an id never decides a path
    told = buy.bought(args(seller=SELLER, payment_tx=TX, payment_chain=11155111, paid_usd="0.011"), PAYER)
    assert told == {"seller": SELLER, "payment_tx": TX, "payment_chain_id": 11155111, "paid_usd": "0.011"}


# ---------------------------------------------------------------- --json: the report a program reads

TEAM, PAYEE = "Call of Agents", "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"
AGENT = {"id": "sign-explainer", "name": "Sign explainer", "pricing": {"price": "0.01"}, "reviews": [],
         "credit": {"tier": "SILVER", "counted": 14, "average": "4.75"}, "provider": {"payout_address": SELLER}}
ORDER = {"error": "payment_required", "invocation_id": "inv_1", "flow_id": "flow-1", "amount_usd": "0.011",
         "merchant_name": TEAM, "pay_to": PAYEE, "network": "sepolia", "coin": "USDC", "chain_id": 11155111,
         "agent": {"id": "sign-explainer", "name": "Sign explainer"}, "pay_with": "scripts/hsp-mcp-pay.py --flow flow-1"}
RESULT = {"result": {"risk": "danger"}, "receipt": {"amount": "0.011", "tx_hash": TX, "chain_id": 11155111, "flow_id": "flow-1"}}
REVIEW = {"id": "rev_1", "status": "recorded", "flags": [], "credit": {"tier": "SILVER", "counted": 15}, "onchain": None}
DECLINED = ("  \x1b[31m✖\x1b[0m Not approved automatically: Amount $0.011 is over the per-payment limit of $0.005\n\n"
            "\x1b[31m✖\x1b[0m Result: declined — Approval before signing was declined\n  Checks: 24 of 24 passed\n")


class Market:
    """Stands in for the market's HTTP API: what each route answers (status, body), and the routes that were asked.
    An exception as the answer is raised, as when the market does not reply."""

    def __init__(self, **answers):
        self.answers = {"agent": (200, AGENT), "order": (402, ORDER), "redeem": (200, RESULT), "review": (201, REVIEW),
                        "ticket": (409, {"error": "review_not_recorded", "message": "Only a recorded review can be put on-chain"}),
                        **answers}
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        route = next((name for name, end in (("order", "/hsp-order"), ("redeem", "/redeem"), ("review", "/me/reviews"),
                                             ("ticket", "/ticket")) if path.endswith(end)), "agent")
        self.asked.append(route)
        answer = self.answers[route]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])


class Pay:
    """Stands in for scripts/hsp-mcp-pay.py: its exit code, the text it prints, and the record it leaves behind."""

    def __init__(self, buy, rc: int = 0, text: str = "\x1b[32m✔\x1b[0m Result: settled\n", record: dict | None = None):
        self.buy, self.rc, self.text, self.record = buy, rc, text, record
        self.cmd: list[str] | None = None
        self.kw: dict = {}

    def __call__(self, cmd, **kw):
        self.cmd, self.kw = cmd, kw
        if self.record:
            (self.buy.PAYMENTS / "flow-1.json").write_text(json.dumps(self.record), encoding="utf-8")
        return SimpleNamespace(returncode=self.rc, stdout=self.text if kw.get("stdout") is not None else None)


@pytest.fixture
def cli(buy, tmp_path, monkeypatch, capsys):
    """Run the script's main() with these arguments against a fake market and a fake payment step. Returns the exit
    code, stdout and stderr; ``cli.pay`` and ``cli.market`` are the fakes of the last run."""
    policy = tmp_path / "policy.json"

    def run(*argv: str, market: Market | None = None, pay: Pay | None = None, **rules) -> tuple[int, str, str]:
        policy.write_text(json.dumps({"payer": PAYER, "max_usd": "0.05", "daily_usd": "0.50", "payees": [PAYEE],
                                      "merchants": [TEAM], **rules}), encoding="utf-8")
        run.market, run.pay = market or Market(), pay or Pay(buy)
        client = httpx.Client(base_url="http://market.test", transport=httpx.MockTransport(run.market))
        monkeypatch.setattr(buy, "login", lambda base, user: client)
        monkeypatch.setattr(buy.subprocess, "run", run.pay)
        monkeypatch.setattr(sys, "argv", ["a2a-buy.py", *(str(policy) if x == "POLICY" else x for x in argv)])
        capsys.readouterr()
        rc = buy.main()
        said = capsys.readouterr()
        return rc, said.out, said.err

    return run


BUY = ("buy", "--agent", "sign-explainer", "--payer", PAYER, "--policy", "POLICY", "--key-file", "key.json", "--input", '{"x": 1}')


def test_json_buy_leaves_one_object_on_stdout_and_the_text_for_people_on_stderr(cli):
    rc, out, err = cli(*BUY, "--json")
    assert rc == 0 and out.endswith("\n") and out.count("\n") == 1  # one line, and nothing else, on stdout
    report = json.loads(out)
    assert report == {"command": "buy", "outcome": "bought", "invocation_id": "inv_1", "flow_id": "flow-1", "payment_tx": TX,
                      "chain_id": 11155111, "amount_usd": "0.011", "result": {"risk": "danger"}}
    assert list(report) == ["command", "outcome", "invocation_id", "flow_id", "payment_tx", "chain_id", "amount_usd", "result"]
    assert "Seller check" in err and "Payment confirmed" in err and "Result: settled" in err  # hsp-mcp-pay.py's text too
    # hsp-mcp-pay.py is run as always, without the flag, and what it prints cannot end up on our stdout
    assert "--json" not in cli.pay.cmd and cli.pay.cmd[cli.pay.cmd.index("--flow") + 1] == "flow-1" and "--auto" in cli.pay.cmd
    assert cli.pay.kw.get("stdout") is not None
    assert cli.market.asked == ["agent", "order", "redeem"]


def test_without_json_everything_is_as_before(cli):
    rc, out, err = cli(*BUY)
    assert rc == 0 and "Payment confirmed" in out and out.rstrip().endswith("}") and err == ""
    assert not out.lstrip().startswith("{") and "stdout" not in cli.pay.kw  # no report line; the payment step prints for itself
    rc, out, _ = cli(*BUY, pay=Pay(cli.pay.buy, rc=3, text=""))
    assert rc == 2 and "not final yet" in out and cli.market.asked == ["agent", "order"]


@pytest.mark.parametrize("change, rc, outcome, reason, asked", [
    # the listed price is over the owner's limit: nothing is ordered
    ({"market": {"agent": (200, {**AGENT, "pricing": {"price": "3.00"}})}}, 1, "refused", "per-payment limit of $0.05", ["agent"]),
    ({"market": {"agent": (404, {"detail": "Not Found"})}}, 1, "refused", "Seller agent not found: sign-explainer", ["agent"]),
    # the market says no to the order (4xx), or could not make it (5xx)
    ({"market": {"order": (403, {"error": "own_agent", "message": "You cannot buy your own agent on this payment rail"})}},
     1, "refused", "You cannot buy your own agent", ["agent", "order"]),
    ({"market": {"order": (502, {"error": "hsp_unreachable", "message": "Could not create the order at HSP: timeout"})}},
     1, "error", "Could not create the order at HSP", ["agent", "order"]),
    # the order names a recipient the policy does not: nothing is paid
    ({"market": {"order": (402, {**ORDER, "pay_to": OTHER})}}, 1, "refused", "not in the policy", ["agent", "order"]),
    # the payment step said no before signing: its marked lines are the reasons
    ({"pay": {"rc": 1, "text": DECLINED}}, 1, "refused", "Not approved automatically: Amount $0.011 is over", ["agent", "order"]),
    # ...or after it wrote a record: the record's result is the reason
    ({"pay": {"rc": 1, "text": DECLINED, "record": {"outcome": "failed", "reason": "The quote expired twice", "checks": [
        {"code": "QUOTE_EXPIRED", "ok": False, "detail": "0s of validity left"}, {"code": "ORDER_PAYEE", "ok": True, "detail": "-"}]}}},
     1, "refused", "payment failed: The quote expired twice", ["agent", "order"]),
    # not final: the money may have moved, so the exit code and the outcome say "do not buy again"
    ({"pay": {"rc": 2, "text": "", "record": {"outcome": "pending", "reason": "Not confirmed yet. Query again with track_payment"}}},
     2, "not_final", "payment pending: Not confirmed yet", ["agent", "order"]),
    ({"pay": {"rc": 3, "text": ""}}, 2, "not_final", "not final yet", ["agent", "order"]),
    # paid, and the market cannot hand out the result yet
    ({"market": {"redeem": (402, {"error": "payment_not_confirmed", "message": "HSP has not confirmed it", "hsp_status": "payment-required"})}},
     2, "not_final", "HSP has not confirmed it (HSP status payment-required)", ["agent", "order", "redeem"]),
    ({"market": {"redeem": (502, {"error": "hsp_unreachable", "message": "Could not check the payment with HSP: timeout"})}},
     1, "not_final", "Could not check the payment with HSP", ["agent", "order", "redeem"]),
    ({"market": {"redeem": httpx.ReadTimeout("the seller agent is still running")}}, 1, "not_final", "ReadTimeout", ["agent", "order", "redeem"]),
    # paid, and the seller agent failed: that is final, and not a result
    ({"market": {"redeem": (502, {"error": "agent_failed", "message": "The agent raised an error"})}},
     1, "error", "The agent raised an error", ["agent", "order", "redeem"]),
])
def test_json_buy_says_how_it_ended_and_exit_codes_stay_as_they_were(cli, buy, change, rc, outcome, reason, asked):
    def fakes() -> dict:
        return {"market": Market(**change.get("market", {})), "pay": Pay(buy, **change.get("pay", {}))}

    got_rc, out, _err = cli(*BUY, "--json", **fakes())
    report = json.loads(out)
    assert out.count("\n") == 1 and (got_rc, report["command"], report["outcome"]) == (rc, "buy", outcome)
    assert any(reason in r for r in report["reasons"]), report["reasons"]
    assert cli.market.asked == asked and "result" not in report and "payment_tx" not in report
    assert ("invocation_id" in report) == ("order" in asked and cli.market.answers["order"][0] == 402)
    assert (cli.pay.cmd is not None) == ("pay" in change or "redeem" in asked)  # the payment step ran only after an accepted order
    try:  # the same run without --json ends with the same exit code
        plain_rc = cli(*BUY, **fakes())[0]
    except SystemExit as e:  # sys.exit("message") is exit code 1
        plain_rc = 1 if isinstance(e.code, str) else e.code
    except httpx.ReadTimeout:  # an uncaught error ends the script with a traceback, which is exit code 1 too
        plain_rc = 1
    assert plain_rc == rc


def test_json_stops_that_are_a_message_and_an_exit_keep_both_and_still_report(cli):
    rc, out, err = cli("buy", "--agent", "sign-explainer", "--payer", PAYER, "--json")
    assert rc == 1 and json.loads(out) == {"command": "buy", "outcome": "error",
                                           "reasons": ["buy needs --agent, --payer, --policy and --key-file"]}
    assert "buy needs --agent" in err
    rc, out, err = cli(*BUY[:-1], "{not json", "--json")
    assert rc == 1 and json.loads(out)["outcome"] == "error" and "✖" not in json.loads(out)["reasons"][0] and "✖" in err


def test_json_order_and_redeem(cli):
    rc, out, err = cli("order", "--agent", "sign-explainer", "--payer", PAYER, "--json")
    assert rc == 0 and json.loads(out) == {"command": "order", "outcome": "ordered", "invocation_id": "inv_1", "flow_id": "flow-1",
                                           "chain_id": 11155111, "amount_usd": "0.011"}
    assert "Order created" in err and "scripts/hsp-mcp-pay.py --flow flow-1" in err and cli.pay.cmd is None  # ordering pays nothing
    rc, out, _ = cli("redeem", "--invocation", "inv_1", "--json")
    assert rc == 0 and json.loads(out) == {"command": "redeem", "outcome": "redeemed", "invocation_id": "inv_1", "flow_id": "flow-1",
                                           "payment_tx": TX, "chain_id": 11155111, "amount_usd": "0.011", "result": {"risk": "danger"}}
    rc, out, _ = cli("redeem", "--invocation", "inv_1", "--json", market=Market(redeem=(200, {"result": None, "receipt": {}})))
    assert rc == 0 and json.loads(out) == {"command": "redeem", "outcome": "redeemed", "invocation_id": "inv_1", "result": None}
    late = Market(redeem=(402, {"error": "payment_not_confirmed", "message": "HSP has not confirmed it", "hsp_status": "payment-required"}))
    rc, out, _ = cli("redeem", "--invocation", "inv_1", "--json", market=late)
    assert rc == 2 and json.loads(out)["outcome"] == "not_final" and "result" not in json.loads(out)
    rc, out, _ = cli("redeem", "--invocation", "inv_9", "--json", market=Market(redeem=(404, {"error": "unknown_order", "message": "Not yours"})))
    assert rc == 1 and json.loads(out)["outcome"] == "refused" and json.loads(out)["reasons"][-1] == "Not yours"


def test_json_review_tells_recorded_held_and_rejected_apart(cli):
    review = ("review", "--invocation", "inv_1", "--score", "4", "--reason", "It named the danger", "--json")
    rc, out, err = cli(*review)
    assert rc == 0 and json.loads(out) == {"command": "review", "outcome": "reviewed", "invocation_id": "inv_1",
                                           "review": {"id": "rev_1", "status": "recorded"}}
    assert "Review recorded (rev_1)" in err and "On-chain record: off" in err

    waiting = {**REVIEW, "onchain": {"status": "unsigned", "network": "hashkey-testnet"}}
    rc, out, _ = cli(*review, market=Market(review=(201, waiting)))  # no key given: stored, and not signed for the chain
    assert rc == 0 and json.loads(out)["outcome"] == "reviewed"
    assert json.loads(out)["review"] == {"id": "rev_1", "status": "recorded", "onchain_status": "unsigned"}

    held = {**waiting, "status": "held", "flags": ["REVIEW_INJECTION_SUSPECTED"]}
    rc, out, _ = cli(*review, market=Market(review=(201, held)))
    report = json.loads(out)
    assert rc == 0 and report["outcome"] == "held" and report["review"]["status"] == "held"
    assert report["reasons"] == ["The market holds this review for its operator to look at (REVIEW_INJECTION_SUSPECTED)"]

    # with the key the script goes on to ask for a voucher, which a held review does not get: the exit code is 1 as
    # it was, and the outcome still says the market has the review
    signing = (*review, "--policy", "POLICY", "--key-file", "key.json")
    rc, out, _ = cli(*signing, market=Market(review=(201, held)), review_rpc="https://node.test",
                     review_resolver="0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217")
    report = json.loads(out)
    assert rc == 1 and report["outcome"] == "held" and cli.market.asked == ["review", "ticket"]
    assert "Only a recorded review can be put on-chain" in report["reasons"]

    rejected = Market(review=(403, {"error": "review_rejected", "violations": [
        {"code": "REVIEW_DUPLICATE", "name": "One review per payment", "detail": "This payment already has a review", "severity": "block"}]}))
    rc, out, _ = cli(*review, market=rejected)
    report = json.loads(out)
    assert rc == 1 and report["outcome"] == "refused" and "review" not in report
    assert report["reasons"] == ["The review was not accepted (HTTP 403)", "[REVIEW_DUPLICATE] This payment already has a review"]


TIERED = {**AGENT, "pricing": {"model": "tiered", "tiers": []}, "price_summary": "$0.01–$0.05 per call",
          "credit": {"tier": "NEW", "counted": 0, "average": None}}
CHAIN_RULES = {"review_rpc": "https://testnet.hsk.xyz", "review_resolver": "0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217",
               "min_onchain_reviews": 1, "new_seller_max_usd": "0.02"}


@pytest.mark.parametrize("amount, rc, outcome, asked", [
    ("0.011", 0, "bought", ["agent", "order", "redeem"]),     # within the new-seller limit once the price is known
    ("0.033", 1, "refused", ["agent", "order"]),              # over it: refused after the order, nothing paid
])
def test_a_seller_with_a_price_list_is_judged_on_the_price_the_order_asks(cli, buy, monkeypatch, amount, rc, outcome, asked):
    async def record(self, resolver, seller):  # the review contract holds nothing for this new seller
        return (0, None)

    monkeypatch.setattr("hspkit.auto_pay.ChainView.review_record", record)
    market = Market(agent=(200, TIERED), order=(402, {**ORDER, "amount_usd": amount}))
    got, out, err = cli(*BUY, "--json", market=market, **CHAIN_RULES)
    report = json.loads(out)
    assert (got, report["outcome"], cli.market.asked) == (rc, outcome, asked), report
    assert "price $0.01–$0.05 per call" in err and "On-chain review record: reviews 0" in err
    if outcome == "refused":
        assert any("paid at most $0.02" in r for r in report["reasons"]) and cli.pay.cmd is None
