#!/usr/bin/env python3
"""Pay one order through the HSP Agentic Payment MCP server, from a wallet the Spend Guard keeps.

    # look only: create the order, take a quote, run the pre-signature checks, sign nothing
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --payer 0x… --amount 1.00 --dry-run

    # real payment (testnet): every step asks before it acts
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --payer 0x… --amount 1.00

    # pay from a key file instead of a guard wallet (a self-custody testnet wallet)
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --key-file path/to/key.json --amount 1.00

    # no questions (an agent runs it): the owner's policy file decides, and the payment chain is asked first
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --key-file key.json --amount 0.01 \\
        --flow FLOW_ID --auto --policy policy.json

    # pay an order that already exists, or only look at its status
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --payer 0x… --amount 1.00 --flow FLOW_ID
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --track FLOW_ID

A person runs this in a terminal: the merchant name, the recipient and the payer are confirmed one by one, and the
script asks again before signing and before submitting, showing what will be signed. To sign or submit, the
amount shown has to be typed back. The key is decrypted inside this process only for the signature and is never
printed. Requests go through HSP_PROXY_URL (the fixed IP).

The prompts stop accidents and plain pipes. They cannot stop a program that drives a pseudo-terminal with the same
user's rights: such a program could also read the guard's key file directly. Who may run this is decided outside
this script.

This path does not apply the wallet's Spend Guard policy yet (limits, allowed merchants). It refuses frozen
wallets and mainnet tokens, and runs the pre-signature checks of hspkit.hsp_mcp_checks.

``--auto --policy FILE`` is the same payment with nobody at the keyboard (hspkit.auto_pay). The policy file is the
owner's: teams and addresses the wallet may pay, the most per payment and per 24 hours, and a node of the payment
chain. Before signing, the chain is asked whether the token contract is the one being signed for, whether either
address is frozen by the token's issuer, whether the money is there and whether the signature's number was used
before. Whatever the policy does not allow is refused: there is nobody to ask. The policy guards against the
other side (a lying seller, order or server) and against the agent's own mistakes. It does not guard against
someone who can run programs as this user: they can read the key file.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from agent_market.guard.custody import Custody
from eth_account import Account
from hspkit.auto_pay import AutoPolicy, ChainView, PolicyError, chain_reasons, decide, load_policy
from hspkit.db import Database
from hspkit.hsp_mcp import MCP_QA_URL, HspMcpClient, HspMcpError
from hspkit.hsp_mcp_checks import HSP_QA_TOOL_PINS, Expected, check_tools
from hspkit.hsp_mcp_pay import PayResult, cart_mandate, pay_order, track_payment
from hspkit.mandate import sign_typed_data
from hspkit.networks import find_token
from hspkit.util import now

ROOT = Path(__file__).resolve().parent.parent
OK, BAD, WARN = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m!\033[0m"


def ask(question: str) -> bool:
    """Only a typed "y" or "yes" is a yes. No terminal (a pipe, an agent) means no."""
    if not sys.stdin.isatty():
        print(f"{question} → not a terminal, so this counts as a no")
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ask_typed(question: str, expected: str) -> bool:
    """A yes that cannot be given by habit: the value on screen has to be typed back exactly."""
    if not sys.stdin.isatty():
        print(f"{question} → not a terminal, so this counts as a no")
        return False
    try:
        return input(f"{question} To go on, type {expected} exactly: ").strip() == expected
    except EOFError:
        return False


RECORDS = ROOT / "logs" / "hsp-mcp-payments"


def record_path(flow_id: str) -> Path:
    """The record file for a flow. The id comes from the server, so it never decides the directory."""
    name = flow_id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", flow_id or "") else "flow-" + hashlib.sha256((flow_id or "").encode()).hexdigest()[:16]
    return RECORDS / f"{name}.json"


def read_record(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_record(path: Path, record: dict[str, Any]) -> None:
    """Whole file or nothing: a half-written record would hide a live signature from the next run."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())  # on disk before it replaces the old record
    os.replace(tmp, path)


def key_from_file(path: str) -> str:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))["key"]
    except (OSError, ValueError, KeyError):
        sys.exit(f'{BAD} Could not read the key file: {path}  (it must look like {{"key": "0x…"}})')


def guard_wallet(data_dir: Path, address: str) -> dict[str, Any]:
    db_path = data_dir / "guard" / "guard.db"
    if not db_path.exists():
        sys.exit(f"No Spend Guard data at {db_path}  (run the app once and the wallets are created)")
    if not (os.environ.get("GUARD_MASTER_KEY") or (data_dir / "guard" / "master.key").exists()):
        sys.exit("The Spend Guard master key is missing (GUARD_MASTER_KEY or guard/master.key)")  # never let Custody make a new one here
    db = Database(db_path)
    row = db.one("SELECT id, label, kind, address, enc_key, frozen FROM wallets WHERE lower(address) = ?", (address.lower(),))
    if row is None:
        known = db.query("SELECT label, kind, address FROM wallets ORDER BY created_at")
        listing = "\n".join(f"  {w['address']}  {w['kind']:<9} {w['label']}" for w in known)
        sys.exit(f"The Spend Guard has no wallet {address}. Wallets it has:\n{listing}")
    return row


def show(res: PayResult, track_cmd: str = "") -> None:
    mark = {"settled": OK, "pending": WARN, "unknown": WARN}.get(res.outcome, BAD)
    print(f"\n{mark} Result: {res.outcome}" + (f" — {res.reason}" if res.reason else ""))
    if track_cmd and res.outcome in ("unknown", "pending"):
        print(f"  To check the status: {track_cmd}")
    print(f"  flow_id {res.flow_id} · payment_request_id {res.payment_request_id}")
    if res.status:
        print(f"  Status {res.status} · team attribution verified: {res.attribution_verified}")
    if res.payment:
        tx = res.payment.get("tx_signature")
        print(f"  Amount {res.payment.get('pay_amount')} · recipient address {res.payment.get('to_pay_address')}" + (f" · tx {tx}" if tx else ""))
    failed = [c for c in res.checks if not c.ok]
    print(f"  Checks: {len(res.checks) - len(failed)} of {len(res.checks)} passed")
    for c in failed:
        print(f"    {BAD if c.severity == 'block' else WARN} [{c.code}] {c.name} — {c.detail}")


def _deadline(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def same_payer(record: dict[str, Any], payer: str) -> bool:
    """A flow's record belongs to the wallet that signed for it. Another wallet must not write into it: that
    would take the first wallet's signature deadline out of sight."""
    return not record.get("payer") or not payer or record["payer"].lower() == payer.lower()


def save(res: PayResult, payer: str = "", *, paid_through: bool = False) -> None:
    """Add this run's result to the flow's record. Earlier results stay in ``history``, and a signature deadline
    that is already written down is never lowered.

    ``paid_through``: the payment run itself came to an orderly end, so its result says whether a signature left
    the wallet and the note made before signing is no longer needed. A status query (``--track``) knows nothing
    about that and must leave the note alone."""
    path = record_path(res.flow_id or "")
    old = read_record(path)
    if not same_payer(old, payer):
        sys.exit(f"{BAD} This order's record belongs to another wallet ({old['payer']}). It is not overwritten: {path}")
    new = {k: v for k, v in res.to_dict().items() if v not in (None, [], "")}
    history = list(old.get("history") or [])
    if old.get("outcome"):
        history.append({k: old.get(k) for k in ("saved_at", "outcome", "reason", "status")})
    record = {**old, **new, "saved_at": now().isoformat(), "payer": payer or old.get("payer") or "", "history": history}
    record["outcome"], record["reason"] = res.outcome, res.reason  # the latest result, even when its reason is empty
    record["signed_until"] = max(_deadline(old.get("signed_until")), _deadline(res.signed_until)) or None
    if paid_through:
        record.pop("signing_until", None)
    write_record(path, record)
    print(f"  Record {path}")


def note_signing(flow_id: str, payer: str, deadline: int, meta: dict[str, Any] | None = None) -> None:
    """Written right before the wallet signs. If the run dies after this, the next run still sees the deadline.
    ``meta``: the signature's one-time number, token and amount, so a later run can ask the chain about it."""
    path = record_path(flow_id)
    old = read_record(path)
    if not same_payer(old, payer):
        sys.exit(f"{BAD} This order's record belongs to another wallet ({old['payer']}). Nothing is signed: {path}")
    meta = meta or {}
    record = {**old, **meta, "flow_id": flow_id, "payer": payer, "signing_until": deadline, "saved_at": now().isoformat()}
    for stale in ("authorization_used", "authorization_checked_at"):  # those were about an earlier signature
        record.pop(stale, None)
    if meta.get("nonce"):
        signed = [x for x in old.get("signatures") or [] if x.get("nonce") != meta["nonce"]]
        record["signatures"] = signed + [{"nonce": meta["nonce"], "amount_token": meta.get("amount_token"),
                                          "at": now().isoformat(), "until": deadline}]
    write_record(path, record)


def _over(r: dict[str, Any]) -> bool:
    """Is this record's payment over, as far as this machine knows? The server reported it settled under our team
    name, and the run that signed came to an orderly end (a run that died after signing leaves signing_until)."""
    return r.get("outcome") == "settled" and r.get("attribution_verified") is True and not r.get("signing_until")


def _spent(r: dict[str, Any]) -> bool:
    """May this record's signature be left out of the wait? Yes when the chain showed its number spent in a block
    it will not take back. A number seen spent only in the newest blocks counts just as long as the payment is
    over: if the record's outcome changes, or the run signs again, that view is no longer enough."""
    if r.get("authorization_used") is not True:
        return False
    return r.get("authorization_seen") != "latest" or _over(r)


def live_signature(payer: str) -> int | None:
    """Latest deadline of a signature this payer may still have out, over every recorded flow. A new order does
    not make an older signature harmless: both could be submitted. A payment the server reports as settled is
    not an exception on the server's word alone: a record stops counting only when the chain was asked and showed
    the signature's number spent (refresh_spent), or when its deadline has passed."""
    latest = 0
    for path in sorted(RECORDS.glob("*.json")) if RECORDS.exists() else []:
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(r, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            # an unreadable record may be hiding a live signature: stop, do not guess
            sys.exit(f"{BAD} Could not read a payment record: {path} ({e}). Check what is in it, move it away and run again")
        if (r.get("payer") or "").lower() not in ("", payer.lower()):  # a record without a payer counts for everyone
            continue
        if _spent(r):  # the chain shows its number spent: it cannot be used again
            continue
        latest = max(latest, _deadline(r.get("signed_until")), _deadline(r.get("signing_until")))
    return latest or None


def chain_view(rpc_url: str) -> ChainView:
    return ChainView(rpc_url)


async def refresh_spent(view: ChainView, payer: str, chain_id: int) -> int:
    """Ask the chain about this wallet's signatures that may still be out. One whose number (EIP-3009 nonce) the
    token contract reports as used can never move money again, so it need not be waited for. Returns how many
    were newly found spent. No answer changes nothing."""
    found = 0
    if await view.chain_id() != chain_id:  # another chain's node would answer about another token
        return 0
    for path in sorted(RECORDS.glob("*.json")) if RECORDS.exists() else []:
        r = read_record(path)
        provisional = r.get("authorization_used") is True and r.get("authorization_seen") == "latest"
        if (r.get("payer") or "").lower() != payer.lower() or (r.get("authorization_used") is True and not provisional):
            continue
        if not (r.get("nonce") and r.get("token") and r.get("chain_id") == chain_id and r.get("protocol") == "eip3009"):
            continue
        if max(_deadline(r.get("signed_until")), _deadline(r.get("signing_until"))) + 120 <= time.time():
            continue
        # "finalized": this answer takes a safeguard away, so it has to be one the chain will not take back.
        # A payment that is over is the one exception (_over). If a reorganisation undid it, the signature could
        # pay once more for that same order, which the wallet agreed to and got its result for. A new signature
        # beside it pays for something else, and both count against the daily limit. So for that record the
        # node's newest view is enough, and a buyer does not wait a quarter of an hour between two purchases.
        # That view stays provisional: it is asked for again on every run until the chain will not take it back,
        # it is dropped when the chain does take it back, and it stops counting the moment the record no longer
        # says the payment is over (_spent). A payment whose result is not known waits for the final answer.
        final = await view.authorization_used(r["token"], payer, r["nonce"], "finalized")
        if final is True:
            write_record(path, {**r, "authorization_used": True, "authorization_checked_at": now().isoformat(),
                                "authorization_seen": "finalized"})
            found += not provisional
            continue
        newest = await view.authorization_used(r["token"], payer, r["nonce"], "latest") if _over(r) else False
        if newest is True and not provisional:
            write_record(path, {**r, "authorization_used": True, "authorization_checked_at": now().isoformat(),
                                "authorization_seen": "latest"})
            found += 1
        elif provisional and newest is False:
            # the chain no longer shows it spent, or the payment is no longer over: the signature is out again
            write_record(path, {k: v for k, v in r.items() if k not in ("authorization_used", "authorization_seen",
                                                                        "authorization_checked_at")})
    return found


def spent_24h(payer: str, decimals: int, but_nonce: str = "") -> Decimal:
    """What this wallet signed for in the last 24 hours, from this machine's records. A signature counts whether
    or not its payment went through: the limit is on what the wallet let out of its hands. ``but_nonce``: the
    signature being decided on now (at the submit step it is already written down)."""
    total, since = Decimal(0), time.time() - 86400
    for path in sorted(RECORDS.glob("*.json")) if RECORDS.exists() else []:
        r = read_record(path)
        if (r.get("payer") or "").lower() != payer.lower():
            continue
        if not (_deadline(r.get("signed_until")) or _deadline(r.get("signing_until"))):
            continue
        try:
            # records from before signatures were listed: one signature, at the time the record was saved
            signed = r.get("signatures") or [{"nonce": r.get("nonce"), "at": r.get("saved_at"), "amount_token": r.get(
                "amount_token") or str(Decimal(int(r["token_total_raw"])) / (Decimal(10) ** decimals))}]
            for x in signed:
                if x.get("nonce") and x["nonce"] == but_nonce:
                    continue
                if datetime.fromisoformat(str(x["at"])).timestamp() >= since:
                    total += Decimal(str(x["amount_token"]))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            sys.exit(f"{BAD} The amount in a payment record cannot be read, so the 24 h limit cannot be worked out: {path}")
    return total


def paid_but_open(payer: str) -> list[str]:
    """Orders whose signature the chain shows as spent while our record does not say "settled": money that
    probably moved for a result nobody has collected. Buying again would pay twice."""
    out = []
    for path in sorted(RECORDS.glob("*.json")) if RECORDS.exists() else []:
        r = read_record(path)
        if (r.get("payer") or "").lower() == payer.lower() and r.get("authorization_used") is True and r.get("outcome") != "settled":
            out.append(str(r.get("flow_id")))
    return out


def _lock(name: str, what: str) -> Any:
    """The lock is held on the open file, so it ends when the caller closes it and also when the process dies."""
    RECORDS.mkdir(parents=True, exist_ok=True)
    path = RECORDS / f"{name}.lock"
    f = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        sys.exit(f"{BAD} Another run is {what} ({path})")
    return f


def lock_payer(payer: str) -> Any:
    """One run per paying wallet at a time: two runs would not see each other's signature."""
    return _lock(payer.lower(), "writing this wallet's payment records")


def lock_flow(flow_id: str) -> Any:
    """One run per order at a time, whichever wallet: two runs would write over each other's record."""
    return _lock("flow-" + record_path(flow_id).stem, "writing this order's record")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--merchant", required=True, help="team name: payments are attributed to it, so it must match exactly")
    ap.add_argument("--pay-to", help="recipient address")
    ap.add_argument("--payer", help="address of a wallet kept by the Spend Guard on this machine")
    ap.add_argument("--key-file", help='pay from this JSON key file ({"key": "0x…"}) instead of a guard wallet')
    ap.add_argument("--amount", default="1.00", help="price in USD")
    ap.add_argument("--label", default="agent call")
    ap.add_argument("--network", default="sepolia")
    ap.add_argument("--coin", default="USDC")
    ap.add_argument("--flow", help="pay this existing order instead of creating one")
    ap.add_argument("--track", metavar="FLOW_ID", help="only query the status of this order")
    ap.add_argument("--dry-run", action="store_true", help="stop before signing")
    ap.add_argument("--auto", action="store_true", help="ask nothing: the policy file and the chain decide")
    ap.add_argument("--policy", help="the owner's policy file for --auto (see hspkit.auto_pay)")
    ap.add_argument("--url", default=os.environ.get("HSP_MCP_URL") or MCP_QA_URL)
    ap.add_argument("--proxy", default=os.environ.get("HSP_PROXY_URL"), help="fixed-IP proxy, e.g. socks5h://127.0.0.1:1080")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR") or str(ROOT / "agent-market" / "data"))
    ap.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for on-chain inclusion")
    a = ap.parse_args()
    a.rules = None
    if a.auto:
        if not a.policy:
            sys.exit("--auto needs --policy")
        try:
            a.rules = load_policy(a.policy)
        except PolicyError as e:
            sys.exit(f"{BAD} {e}")

    token = find_token(a.network, a.coin)
    if token is None:
        sys.exit(f"Unsupported network or token: {a.network}:{a.coin}")
    if not token.testnet:
        sys.exit("This script does not pay with mainnet tokens")

    async with HspMcpClient(a.url, proxy=a.proxy, client_name="agent-market") as client:
        if a.track:
            exp = Expected(a.merchant, "", a.amount, "", token.chain_id, token.contract)
            locks = [lock_flow(a.track)]  # not while a payment run is writing this order's record
            try:
                known = read_record(record_path(a.track))  # only a payment this machine signed has a record
                if known.get("payer"):
                    locks.append(lock_payer(known["payer"]))
                res = await track_payment(client, exp, a.track, timeout=a.timeout)
                show(res)
                if known:
                    save(res)
            finally:
                for lock in locks:
                    lock.close()
            return 0
        if not (a.pay_to and (a.payer or a.key_file)):
            sys.exit("--pay-to is needed, and either --payer or --key-file")
        file_key: str | None = None
        if a.key_file:
            file_key = key_from_file(a.key_file)
            address = Account.from_key(file_key).address
            if a.payer and a.payer.lower() != address.lower():
                sys.exit(f"{BAD} --payer differs from the key file's address ({address})")
            wallet = {"address": address, "label": f"key file {Path(a.key_file).name}", "frozen": 0, "enc_key": None}
        else:
            wallet = guard_wallet(Path(a.data_dir), a.payer)
        if wallet["frozen"]:
            sys.exit(f"{BAD} The wallet is frozen: {wallet['label']}")
        print(f"HSP MCP {a.url}  proxy {a.proxy or 'none'}")
        print(f"Payment {a.amount} USD · {token.coin} · {token.network}")
        payer = wallet["address"]
        lock = lock_payer(payer)
        try:
            return await pay(a, client, token, wallet, file_key)
        finally:
            lock.close()


async def pay(a: argparse.Namespace, client: HspMcpClient, token: Any, wallet: dict[str, Any], file_key: str | None) -> int:
    payer = wallet["address"]
    rules: AutoPolicy | None = a.rules
    view = chain_view(rules.rpcs[token.chain_id]) if rules and token.chain_id in rules.rpcs else None
    if rules and payer.lower() != rules.payer:
        sys.exit(f"{BAD} This policy belongs to wallet {rules.payer}. It cannot be used for the paying wallet {payer}")
    if view is not None and await refresh_spent(view, payer, token.chain_id):
        print(f"{OK} The chain shows an earlier signature as already used (it cannot be used again)")
    open_flows = [f for f in paid_but_open(payer) if f != a.flow] if rules else []
    if open_flows:
        sys.exit(f"{BAD} The signature for an earlier order ({', '.join(open_flows)}) was used on chain, but the result of "
                 f"that payment is not confirmed. The money may have left the wallet, so no new payment is made. "
                 f"Check that order with --track first and collect its result")
    alive = live_signature(payer)
    if alive and alive + 120 > time.time():
        # before an order is created: a new order would not make the older signature harmless
        sys.exit(f"{BAD} An earlier signature from this wallet is still valid for {int(alive + 120 - time.time())}s. "
                 f"To avoid paying twice, run again after that. A finished payment stops counting as soon as your node "
                 f"shows its signature as used; a payment whose result is not known waits until the chain makes it "
                 f"final or the signature expires (records: {RECORDS})")

    if a.url.rstrip("/") == MCP_QA_URL.rstrip("/"):
        (pinned,) = check_tools(await client.list_tools(), HSP_QA_TOOL_PINS)
        print(f"{OK if pinned.ok else WARN} {pinned.name}: {pinned.detail}")
        if not pinned.ok and (rules or not ask("The tool definitions differ from the ones recorded when this client was written. Continue anyway?")):
            return 1  # with nobody to ask, a changed tool definition stops the payment
    elif rules and a.url.rstrip("/") not in rules.servers:
        sys.exit(f"{BAD} No tool definitions are recorded for this server and it is not in the policy's servers: {a.url}")
    else:
        print(f"{WARN} No tool definitions are recorded for this server, so they are not compared")

    if rules:
        # nobody is asked: the team and the recipient have to be in the owner's policy
        if a.merchant not in rules.merchants or (a.pay_to or "").lower() not in rules.payees:
            sys.exit(f"{BAD} Team name or recipient address not in the policy: '{a.merchant}' → {a.pay_to}")
        if not token.stable:
            sys.exit(f"{BAD} Auto-pay handles dollar stablecoins only (the limits are in dollars)")
        print(f"{OK} Policy: ${rules.max_usd} per payment, ${rules.daily_usd} per 24 h · paying wallet {wallet['address']}")
    else:
        # the server asks for each of these to be confirmed on its own
        if not ask(f"Is the merchant (team) name '{a.merchant}' correct?"):
            return 1
        if not ask(f"Is the recipient address {a.pay_to} correct?"):
            return 1
        if not ask(f"Is the paying wallet {wallet['address']} ({wallet['label']}) correct?"):
            return 1

    flow_id = a.flow
    if flow_id and not same_payer(read_record(record_path(flow_id)), payer):
        # one order, one paying wallet: the other wallet's signature for it may still be alive
        sys.exit(f"{BAD} The records show this order was signed for with another wallet. Go on with that wallet or "
                 f"create a new order ({record_path(flow_id)})")
    if not flow_id:
        stamp = f"{int(time.time())}-{os.urandom(3).hex()}"  # two orders in one second must not share an id
        cart = cart_mandate(order_id=f"order-{stamp}", payment_request_id=f"pr-{stamp}", label=a.label,
                            amount_usd=a.amount, token=token, cart_expiry=now() + timedelta(minutes=30))
        created = await client.create_order(a.merchant, a.pay_to, cart)
        flow_id = created["flow_id"]
        print(f"{OK} Order created: flow_id {flow_id}\n  {created.get('payment_url')}")

    meta: dict[str, Any] = {}  # what the signature is about, written down with its deadline before signing

    async def approve(step: str, facts: dict[str, Any]) -> bool:
        title = "Before signing" if step == "sign" else "Before submitting"
        meta.update(nonce=facts.get("nonce"), token=facts.get("token_address"), chain_id=facts.get("chain_id"),
                    protocol=facts.get("protocol"), amount_token=str(facts["token_amount"]).split()[0])
        print(f"\n── {title} ──")
        print(f"  Recipient   {facts['pay_to']}  (address in the signature {facts['signed_to']})")
        print(f"  Payer       {facts['payer']}")
        print(f"  Amount      {facts['token_amount']}  (raw value {facts['token_total_raw']}, order {facts['amount_usd']} USD)")
        print(f"  Network     {facts['network']} (chain {facts['chain_id']}) · token {facts['token_address']}")
        print(f"  Signature   valid for {facts['valid_for_sec']}s · quote expires {facts['quote_expires_at']}")
        for w in facts["warnings"]:
            print(f"  {WARN} {w}")
        why = None
        if rules:
            why = decide(rules, step, facts, spent_24h(payer, token.decimals, str(facts.get("nonce") or "")))
            if why is None and step == "sign":
                if view is not None:
                    why = "; ".join(await chain_reasons(view, facts)) or None
                elif rules.chain_checks:
                    why = f"The policy names no node (rpcs) for the payment chain ({token.chain_id}), so the chain cannot be asked"
            print(f"  {BAD} Not approved automatically: {why}" if why else f"  {OK} Policy and chain checks passed: approved automatically")
        if a.dry_run:
            print("  --dry-run: stopping here. Nothing is signed")
            return False
        if rules:
            return why is None
        amount = facts["token_amount"].split()[0]
        return ask_typed("About to sign." if step == "sign" else "About to submit to HSP. Tokens will really leave the wallet.", amount)

    def sign(to_sign: dict[str, Any]) -> str:
        key = file_key or Custody(Path(a.data_dir) / "guard").unseal(wallet["enc_key"])
        return sign_typed_data(key, to_sign)

    flow_lock = lock_flow(flow_id)
    try:
        return await pay_flow(a, client, token, payer, flow_id, alive, sign, approve, meta)
    finally:
        flow_lock.close()


async def pay_flow(a: argparse.Namespace, client: HspMcpClient, token: Any, payer: str, flow_id: str,
                   alive: int | None, sign: Any, approve: Any, meta: dict[str, Any]) -> int:
    if not same_payer(read_record(record_path(flow_id)), payer):  # looked at again under the order's lock
        sys.exit(f"{BAD} The records show this order was signed for with another wallet ({record_path(flow_id)})")
    exp = Expected(a.merchant, a.pay_to, a.amount, payer, token.chain_id, token.contract)
    track_cmd = (f'.venv/bin/python scripts/hsp-mcp-pay.py --merchant "{a.merchant}" --network {a.network} '
                 f"--coin {a.coin} --amount {a.amount} --track {flow_id}" + (f" --proxy {a.proxy}" if a.proxy else ""))
    try:
        res = await pay_order(client, flow_id, exp, sign=sign, approve=approve, timeout=a.timeout,
                              prior_signed_until=alive,
                              on_signing=lambda deadline: note_signing(flow_id, payer, deadline, meta))
    except HspMcpError as e:
        sys.exit(f"{BAD} HSP error: {e}")
    show(res, track_cmd)
    if (res.signed_until and res.signed_until != alive) or record_path(flow_id).exists():
        # whenever a signature may exist, keep its deadline: the next run must not sign over it
        save(res, payer, paid_through=True)
        if a.rules:  # who let this one through
            path = record_path(flow_id)
            write_record(path, {**read_record(path), "approved_by": "policy", "policy_file": str(a.policy),
                                "policy_limits": {"max_usd": str(a.rules.max_usd), "daily_usd": str(a.rules.daily_usd)}})
    # 0 paid · 2 not final yet · 3 not known (it may have been paid: look, do not pay again) · 1 not paid
    return 0 if res.outcome == "settled" or a.dry_run else {"pending": 2, "unknown": 3}.get(res.outcome, 1)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
