#!/usr/bin/env python3
"""Pay one order through the HSP Agentic Payment MCP server, from a wallet the Spend Guard keeps.

    # look only: create the order, take a quote, run the pre-signature checks, sign nothing
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --payer 0x… --amount 1.00 --dry-run

    # real payment (testnet): every step asks before it acts
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --payer 0x… --amount 1.00

    # pay from a key file instead of a guard wallet (e.g. the gateway's testnet relayer wallet)
    .venv/bin/python scripts/hsp-mcp-pay.py --merchant "Team Name" --pay-to 0x… --key-file path/to/key.json --amount 1.00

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
from datetime import timedelta
from pathlib import Path
from typing import Any

from agent_market.guard.custody import Custody
from eth_account import Account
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
        print(f"{question} → 터미널이 아니라서 거절로 처리합니다")
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ask_typed(question: str, expected: str) -> bool:
    """A yes that cannot be given by habit: the value on screen has to be typed back exactly."""
    if not sys.stdin.isatty():
        print(f"{question} → 터미널이 아니라서 거절로 처리합니다")
        return False
    try:
        return input(f"{question} 진행하려면 {expected} 를 그대로 입력하세요: ").strip() == expected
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
        sys.exit(f'{BAD} 키 파일을 읽지 못했습니다: {path}  ({{"key": "0x…"}} 형식이어야 합니다)')


def guard_wallet(data_dir: Path, address: str) -> dict[str, Any]:
    db_path = data_dir / "guard" / "guard.db"
    if not db_path.exists():
        sys.exit(f"가드 데이터가 없습니다: {db_path}  (앱을 한 번 실행하면 지갑이 만들어집니다)")
    if not (os.environ.get("GUARD_MASTER_KEY") or (data_dir / "guard" / "master.key").exists()):
        sys.exit("가드 마스터 키가 없습니다 (GUARD_MASTER_KEY 또는 guard/master.key)")  # never let Custody make a new one here
    db = Database(db_path)
    row = db.one("SELECT id, label, kind, address, enc_key, frozen FROM wallets WHERE lower(address) = ?", (address.lower(),))
    if row is None:
        known = db.query("SELECT label, kind, address FROM wallets ORDER BY created_at")
        listing = "\n".join(f"  {w['address']}  {w['kind']:<9} {w['label']}" for w in known)
        sys.exit(f"가드에 {address} 지갑이 없습니다. 있는 지갑:\n{listing}")
    return row


def show(res: PayResult, track_cmd: str = "") -> None:
    mark = {"settled": OK, "pending": WARN, "unknown": WARN}.get(res.outcome, BAD)
    print(f"\n{mark} 결과: {res.outcome}" + (f" — {res.reason}" if res.reason else ""))
    if track_cmd and res.outcome in ("unknown", "pending"):
        print(f"  상태 확인 명령: {track_cmd}")
    print(f"  flow_id {res.flow_id} · payment_request_id {res.payment_request_id}")
    if res.status:
        print(f"  상태 {res.status} · 팀 귀속 확인 {res.attribution_verified}")
    if res.payment:
        tx = res.payment.get("tx_signature")
        print(f"  금액 {res.payment.get('pay_amount')} · 받는 주소 {res.payment.get('to_pay_address')}" + (f" · tx {tx}" if tx else ""))
    failed = [c for c in res.checks if not c.ok]
    print(f"  대조 {len(res.checks)}개 중 {len(res.checks) - len(failed)}개 통과")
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
        sys.exit(f"{BAD} 이 주문의 기록은 다른 지갑({old['payer']})의 것입니다. 덮어쓰지 않습니다: {path}")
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
    print(f"  기록 {path}")


def note_signing(flow_id: str, payer: str, deadline: int) -> None:
    """Written right before the wallet signs. If the run dies after this, the next run still sees the deadline."""
    path = record_path(flow_id)
    old = read_record(path)
    if not same_payer(old, payer):
        sys.exit(f"{BAD} 이 주문의 기록은 다른 지갑({old['payer']})의 것입니다. 서명하지 않습니다: {path}")
    write_record(path, {**old, "flow_id": flow_id, "payer": payer, "signing_until": deadline,
                        "saved_at": now().isoformat()})


def live_signature(payer: str) -> int | None:
    """Latest deadline of a signature this payer may still have out, over every recorded flow. A new order does
    not make an older signature harmless: both could be submitted. A payment the server reports as settled is
    not an exception: that is the server's word, and only the deadline passing is something we can be sure of."""
    latest = 0
    for path in sorted(RECORDS.glob("*.json")) if RECORDS.exists() else []:
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(r, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            # an unreadable record may be hiding a live signature: stop, do not guess
            sys.exit(f"{BAD} 결제 기록을 읽을 수 없습니다: {path} ({e}). 내용을 확인하고 옮긴 뒤 다시 실행하세요")
        if (r.get("payer") or "").lower() not in ("", payer.lower()):  # a record without a payer counts for everyone
            continue
        latest = max(latest, _deadline(r.get("signed_until")), _deadline(r.get("signing_until")))
    return latest or None


def _lock(name: str, what: str) -> Any:
    """The lock is held on the open file, so it ends when the caller closes it and also when the process dies."""
    RECORDS.mkdir(parents=True, exist_ok=True)
    path = RECORDS / f"{name}.lock"
    f = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        sys.exit(f"{BAD} {what} 다른 실행이 진행 중입니다 ({path})")
    return f


def lock_payer(payer: str) -> Any:
    """One run per paying wallet at a time: two runs would not see each other's signature."""
    return _lock(payer.lower(), "이 지갑의 결제 기록을 쓰는")


def lock_flow(flow_id: str) -> Any:
    """One run per order at a time, whichever wallet: two runs would write over each other's record."""
    return _lock("flow-" + record_path(flow_id).stem, "이 주문의 기록을 쓰는")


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
    ap.add_argument("--url", default=os.environ.get("HSP_MCP_URL") or MCP_QA_URL)
    ap.add_argument("--proxy", default=os.environ.get("HSP_PROXY_URL"), help="fixed-IP proxy, e.g. socks5h://127.0.0.1:1080")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR") or str(ROOT / "agent-market" / "data"))
    ap.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for on-chain inclusion")
    a = ap.parse_args()

    token = find_token(a.network, a.coin)
    if token is None:
        sys.exit(f"지원하지 않는 네트워크·토큰입니다: {a.network}:{a.coin}")
    if not token.testnet:
        sys.exit("메인넷 토큰은 이 스크립트로 결제하지 않습니다")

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
            sys.exit("--pay-to 와, --payer 또는 --key-file 이 필요합니다")
        file_key: str | None = None
        if a.key_file:
            file_key = key_from_file(a.key_file)
            address = Account.from_key(file_key).address
            if a.payer and a.payer.lower() != address.lower():
                sys.exit(f"{BAD} --payer 가 키 파일의 주소({address})와 다릅니다")
            wallet = {"address": address, "label": f"키 파일 {Path(a.key_file).name}", "frozen": 0, "enc_key": None}
        else:
            wallet = guard_wallet(Path(a.data_dir), a.payer)
        if wallet["frozen"]:
            sys.exit(f"{BAD} 지갑이 동결돼 있습니다: {wallet['label']}")
        print(f"HSP MCP {a.url}  프록시 {a.proxy or '없음'}")
        print(f"결제 {a.amount} USD · {token.coin} · {token.network}")
        payer = wallet["address"]
        lock = lock_payer(payer)
        try:
            return await pay(a, client, token, wallet, file_key)
        finally:
            lock.close()


async def pay(a: argparse.Namespace, client: HspMcpClient, token: Any, wallet: dict[str, Any], file_key: str | None) -> int:
    payer = wallet["address"]
    alive = live_signature(payer)
    if alive and alive + 120 > time.time():
        # before an order is created: a new order would not make the older signature harmless
        sys.exit(f"{BAD} 이 지갑으로 앞서 만든 서명이 아직 {int(alive + 120 - time.time())}초 유효합니다. "
                 f"이중 결제를 막기 위해 그 뒤에 다시 실행하세요. 앞 결제가 끝났더라도 서명 수명이 다할 때까지 "
                 f"기다립니다 (기록: {RECORDS})")

    if a.url.rstrip("/") == MCP_QA_URL.rstrip("/"):
        (pinned,) = check_tools(await client.list_tools(), HSP_QA_TOOL_PINS)
        print(f"{OK if pinned.ok else WARN} {pinned.name}: {pinned.detail}")
        if not pinned.ok and not ask("이 클라이언트를 만들 때와 도구 정의가 다릅니다. 그래도 계속합니까?"):
            return 1
    else:
        print(f"{WARN} 이 서버의 도구 정의는 기록해 둔 것이 없어 대조하지 않습니다")

    # the server asks for each of these to be confirmed on its own
    if not ask(f"가맹점(팀) 이름이 '{a.merchant}' 맞습니까?"):
        return 1
    if not ask(f"받는 주소가 {a.pay_to} 맞습니까?"):
        return 1
    if not ask(f"내는 지갑이 {wallet['address']} ({wallet['label']}) 맞습니까?"):
        return 1

    flow_id = a.flow
    if flow_id and not same_payer(read_record(record_path(flow_id)), payer):
        # one order, one paying wallet: the other wallet's signature for it may still be alive
        sys.exit(f"{BAD} 이 주문은 다른 지갑으로 서명한 기록이 있습니다. 그 지갑으로 진행하거나 새 주문을 만드세요 "
                 f"({record_path(flow_id)})")
    if not flow_id:
        stamp = int(time.time())
        cart = cart_mandate(order_id=f"order-{stamp}", payment_request_id=f"pr-{stamp}", label=a.label,
                            amount_usd=a.amount, token=token, cart_expiry=now() + timedelta(minutes=30))
        created = await client.create_order(a.merchant, a.pay_to, cart)
        flow_id = created["flow_id"]
        print(f"{OK} 주문 생성: flow_id {flow_id}\n  {created.get('payment_url')}")

    def approve(step: str, facts: dict[str, Any]) -> bool:
        title = "서명 전 확인" if step == "sign" else "제출 전 확인"
        print(f"\n── {title} ──")
        print(f"  받는 주소   {facts['pay_to']}  (서명에 들어가는 주소 {facts['signed_to']})")
        print(f"  내는 주소   {facts['payer']}")
        print(f"  금액        {facts['token_amount']}  (원시 값 {facts['token_total_raw']}, 주문 {facts['amount_usd']} USD)")
        print(f"  네트워크    {facts['network']} (chain {facts['chain_id']}) · 토큰 {facts['token_address']}")
        print(f"  서명 유효   {facts['valid_for_sec']}초 · 견적 만료 {facts['quote_expires_at']}")
        for w in facts["warnings"]:
            print(f"  {WARN} {w}")
        if a.dry_run:
            print("  --dry-run: 여기서 멈춥니다. 서명하지 않습니다")
            return False
        amount = facts["token_amount"].split()[0]
        return ask_typed("서명합니다." if step == "sign" else "HSP 에 제출합니다. 실제로 토큰이 나갑니다.", amount)

    def sign(to_sign: dict[str, Any]) -> str:
        key = file_key or Custody(Path(a.data_dir) / "guard").unseal(wallet["enc_key"])
        return sign_typed_data(key, to_sign)

    flow_lock = lock_flow(flow_id)
    try:
        return await pay_flow(a, client, token, payer, flow_id, alive, sign, approve)
    finally:
        flow_lock.close()


async def pay_flow(a: argparse.Namespace, client: HspMcpClient, token: Any, payer: str, flow_id: str,
                   alive: int | None, sign: Any, approve: Any) -> int:
    if not same_payer(read_record(record_path(flow_id)), payer):  # looked at again under the order's lock
        sys.exit(f"{BAD} 이 주문은 다른 지갑으로 서명한 기록이 있습니다 ({record_path(flow_id)})")
    exp = Expected(a.merchant, a.pay_to, a.amount, payer, token.chain_id, token.contract)
    track_cmd = (f'.venv/bin/python scripts/hsp-mcp-pay.py --merchant "{a.merchant}" --network {a.network} '
                 f"--coin {a.coin} --amount {a.amount} --track {flow_id}" + (f" --proxy {a.proxy}" if a.proxy else ""))
    try:
        res = await pay_order(client, flow_id, exp, sign=sign, approve=approve, timeout=a.timeout,
                              prior_signed_until=alive,
                              on_signing=lambda deadline: note_signing(flow_id, payer, deadline))
    except HspMcpError as e:
        sys.exit(f"{BAD} HSP 오류: {e}")
    show(res, track_cmd)
    if (res.signed_until and res.signed_until != alive) or record_path(flow_id).exists():
        # whenever a signature may exist, keep its deadline: the next run must not sign over it
        save(res, payer, paid_through=True)
    return 0 if res.outcome in ("settled", "pending") or a.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
