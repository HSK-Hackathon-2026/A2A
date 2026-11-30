#!/usr/bin/env python3
"""Deploy the ReviewResolver, register the review schema in EAS, and write reviews as attestations.

    (cd contracts && forge build)                       # once: compile the contract
    .venv/bin/python scripts/review-attest.py plan      # read-only: deployer, balance, gas estimate
    .venv/bin/python scripts/review-attest.py deploy    # two transactions: deploy, then register the schema
    .venv/bin/python scripts/review-attest.py attest --ref inv_… --seller 0x… --payer 0x… --amount 1.00 --score 5 --reason "…"
    .venv/bin/python scripts/review-attest.py show --seller 0x…

The signing key is the gateway relayer's (the testnet gas wallet in hsp-gateway-sandbox/.secrets) unless
--key-file names another one; with --key-file the HSK_RELAYER_KEY environment variable is ignored. The signer
deploys the resolver and is its attester. --owner names the address that may manage attesters: on testnet it
defaults to the signer, on mainnet it must be a different address, and the relayer key is not accepted there.

Commands that send a transaction show what they send and ask for the network name to be typed back; without a
terminal they refuse. Mainnet needs --allow-mainnet. Results are kept in contracts/deployments/<network>.json,
written as soon as the contract is deployed, so a run that stopped before the schema was registered resumes.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address
from hsp_gateway.onchain import load_relayer_key, relayer_key_file
from hspkit.attestation import (
    EAS_ADDRESS,
    REVIEW_SCHEMA,
    SCHEMA_REGISTRY_ADDRESS,
    attest_calldata,
    payment_ref,
    register_calldata,
    review_data,
    schema_uid,
)

ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = ROOT / "contracts" / "out" / "ReviewResolver.sol" / "ReviewResolver.json"
NETWORKS: dict[str, dict[str, Any]] = {
    "hashkey-testnet": {"chain_id": 133, "rpc": "https://testnet.hsk.xyz", "explorer": "https://testnet-explorer.hsk.xyz"},
    "hashkey": {"chain_id": 177, "rpc": "https://mainnet.hsk.xyz", "explorer": "https://hsk.blockscout.com", "mainnet": True},
}
OK, BAD, WARN = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m!\033[0m"


class Chain:
    def __init__(self, name: str):
        self.name, self.spec = name, NETWORKS[name]
        self._id = 0

    def rpc(self, method: str, params: list[Any]) -> Any:
        self._id += 1
        r = httpx.post(self.spec["rpc"], json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, timeout=30).json()
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error'].get('message')}")
        return r.get("result")

    def call(self, to: str, signature: str, types: list[str], args: list[Any], out: list[str]) -> tuple:
        data = "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()
        return decode(out, bytes.fromhex(self.rpc("eth_call", [{"to": to, "data": data}, "latest"])[2:]))

    def estimate(self, sender: str, to: str | None, data: str) -> tuple[int, int]:
        tx = {"from": sender, "data": data, **({"to": to} if to else {})}
        return int(self.rpc("eth_estimateGas", [tx]), 16), int(self.rpc("eth_gasPrice", []), 16)

    def send(self, key: str, to: str | None, data: str) -> dict[str, Any]:
        sender = Account.from_key(key).address
        gas, price = self.estimate(sender, to, data)
        tx = {"chainId": self.spec["chain_id"], "nonce": int(self.rpc("eth_getTransactionCount", [sender, "pending"]), 16),
              "gas": gas * 12 // 10, "gasPrice": price, "value": 0, "data": data, **({"to": to} if to else {})}
        signed = Account.sign_transaction(tx, key)
        tx_hash = self.rpc("eth_sendRawTransaction", ["0x" + bytes(signed.raw_transaction).hex()])
        print(f"  보냄 {tx_hash}")
        for _ in range(90):
            receipt = self.rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt:
                if int(receipt["status"], 16) != 1:
                    raise RuntimeError(f"거래가 실패했습니다: {tx_hash}")
                return receipt
            time.sleep(2)
        raise RuntimeError(f"영수증을 받지 못했습니다(아직 처리 중일 수 있음): {tx_hash}")


def confirm(chain: Chain, what: str) -> bool:
    """Only the network name typed back in a terminal lets a transaction go out."""
    if not sys.stdin.isatty():
        print(f"{BAD} {what} → 터미널이 아니라서 보내지 않습니다")
        return False
    try:
        return input(f"{what} 보내려면 네트워크 이름 {chain.name} 을 입력하세요: ").strip() == chain.name
    except EOFError:
        return False


def deployment_file(chain: Chain) -> Path:
    return ROOT / "contracts" / "deployments" / f"{chain.name}.json"


def load_deployment(chain: Chain) -> dict[str, Any]:
    path = deployment_file(chain)
    if not path.exists():
        sys.exit(f"{BAD} 아직 배포 기록이 없습니다: {path}  (먼저 deploy)")
    return json.loads(path.read_text(encoding="utf-8"))


def creation_code(owner: str, attester: str) -> str:
    if shutil.which("forge"):  # never deploy a build that is older than the source
        built = subprocess.run(["forge", "build", "--offline"], cwd=ROOT / "contracts", capture_output=True, text=True)
        if built.returncode != 0:
            sys.exit(f"{BAD} forge build 실패:\n{built.stderr[-800:]}")
    if not ARTIFACT.exists():
        sys.exit(f"{BAD} 컴파일 결과가 없습니다. 먼저 (cd contracts && forge build) 를 실행하세요")
    bytecode = json.loads(ARTIFACT.read_text(encoding="utf-8"))["bytecode"]["object"]
    return bytecode + encode(["address", "address", "address"], [EAS_ADDRESS, owner, attester]).hex()


def signing_key(key_file: str | None, mainnet: bool) -> str:
    """With --key-file, that file and nothing else. Otherwise the gateway relayer key, which is testnet-only."""
    if key_file:
        path = Path(key_file)
        if not path.exists():
            sys.exit(f"{BAD} 키 파일이 없습니다: {path}")
        return json.loads(path.read_text(encoding="utf-8"))["key"]
    if mainnet:
        sys.exit(f"{BAD} 메인넷에서는 게이트웨이 relayer 키를 쓰지 않습니다. --key-file 로 전용 키를 지정하세요")
    if not relayer_key_file().exists():
        sys.exit(f"{BAD} 키 파일이 없습니다: {relayer_key_file()}")
    return load_relayer_key(create=False)


def verify_deployment(chain: Chain, resolver: str, owner: str) -> str:
    """Read the deployed contract back: it must be the one we meant to deploy."""
    (schema,) = chain.call(resolver, "SCHEMA()", [], [], ["string"])
    (eas,) = chain.call(resolver, "eas()", [], [], ["address"])
    (got_owner,) = chain.call(resolver, "owner()", [], [], ["address"])
    (uid,) = chain.call(resolver, "schemaUid()", [], [], ["bytes32"])
    expected = schema_uid(REVIEW_SCHEMA, resolver)
    if (schema != REVIEW_SCHEMA or to_checksum_address(eas) != to_checksum_address(EAS_ADDRESS)
            or to_checksum_address(got_owner) != to_checksum_address(owner) or "0x" + uid.hex() != expected):
        sys.exit(f"{BAD} 배포된 컨트랙트가 기대와 다릅니다 (schema/eas/owner/schemaUid). 이 주소를 쓰지 마세요: {resolver}")
    return expected


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["plan", "deploy", "attest", "show"])
    ap.add_argument("--network", default="hashkey-testnet", choices=sorted(NETWORKS))
    ap.add_argument("--allow-mainnet", action="store_true")
    ap.add_argument("--key-file", help="JSON key file like the gateway relayer's (default: that file)")
    ap.add_argument("--owner", help="address that will manage attesters (default on testnet: the signer)")
    ap.add_argument("--ref", help="payment reference: an invocation id or an HSP flow_id")
    ap.add_argument("--seller")
    ap.add_argument("--payer")
    ap.add_argument("--amount", help="price paid, USD")
    ap.add_argument("--score", type=int)
    ap.add_argument("--reason", default="")
    a = ap.parse_args()
    chain = Chain(a.network)
    if chain.spec.get("mainnet") and not a.allow_mainnet and a.command in ("deploy", "attest"):
        sys.exit(f"{BAD} 메인넷은 --allow-mainnet 을 붙여야 합니다. 실제 HSK 가 가스로 나갑니다")

    if a.command == "show":
        d = load_deployment(chain)
        seller = to_checksum_address(a.seller) if a.seller else None
        print(f"{chain.name}  resolver {d['resolver']}  schema {d['schema_uid']}")
        if seller:
            (count,) = chain.call(d["resolver"], "reviewCount(address)", ["address"], [seller], ["uint64"])
            (avg,) = chain.call(d["resolver"], "averageTimes100(address)", ["address"], [seller], ["uint256"])
            print(f"  판매자 {seller}: 리뷰 {count}개, 평균 {avg / 100:.2f}")
        if a.ref:
            (uid,) = chain.call(d["resolver"], "reviewOf(bytes32)", ["bytes32"], [payment_ref(a.ref)], ["bytes32"])
            print(f"  결제 {a.ref}: 보증서 0x{uid.hex()}")
        return 0

    mainnet = bool(chain.spec.get("mainnet"))
    key = signing_key(a.key_file, mainnet)
    me = Account.from_key(key).address
    owner = to_checksum_address(a.owner) if a.owner else me
    if mainnet and a.command in ("plan", "deploy") and owner == me:
        sys.exit(f"{BAD} 메인넷에서는 --owner 로 서명 키와 다른 주소를 지정하세요 (소유자 키와 기록자 키를 분리)")
    balance = int(chain.rpc("eth_getBalance", [me, "latest"]), 16)
    print(f"{chain.name} (chain {chain.spec['chain_id']})  서명 주소 {me}  잔액 {balance / 1e18:.6f} HSK")

    if a.command in ("plan", "deploy"):
        path = deployment_file(chain)
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if record and record.get("register_tx"):
            sys.exit(f"{WARN} 이미 배포돼 있습니다: {record['resolver']} (기록 {path}). 새로 배포하려면 그 파일을 옮기세요")
        print(f"  소유자 {owner}" + ("  (서명 키와 같음: 테스트넷에서만 권장)" if owner == me else ""))
        if record is None:
            code = creation_code(owner, me)
            gas, price = chain.estimate(me, None, code)
            need = gas * 12 // 10 * price
            print(f"  배포 예상 가스 {gas:,} × {price / 1e9:.4f} gwei ≈ {need / 1e18:.6f} HSK (스키마 등록은 그보다 훨씬 적음)")
            if a.command == "plan":
                print(f"  {OK if balance > need * 2 else WARN} 잔액 {'충분' if balance > need * 2 else '부족: faucet 에서 HSK 를 받으세요'}")
                return 0
            if not confirm(chain, "컨트랙트 배포 거래를"):
                return 1
            receipt = chain.send(key, None, code)
            resolver = to_checksum_address(receipt["contractAddress"])
            uid = verify_deployment(chain, resolver, owner)
            record = {"network": chain.name, "chain_id": chain.spec["chain_id"], "resolver": resolver, "schema_uid": uid,
                      "schema": REVIEW_SCHEMA, "eas": EAS_ADDRESS, "owner": owner, "attester": me,
                      "deploy_tx": receipt["transactionHash"], "register_tx": None}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")  # before the second transaction
            print(f"{OK} ReviewResolver {resolver}")
        elif a.command == "plan":
            print(f"  {WARN} 컨트랙트는 배포됐고 스키마 등록이 남았습니다: {record['resolver']}. deploy 를 다시 실행하면 이어서 합니다")
            return 0
        resolver, uid = record["resolver"], record["schema_uid"]
        (found,) = chain.call(SCHEMA_REGISTRY_ADDRESS, "getSchema(bytes32)", ["bytes32"], [bytes.fromhex(uid[2:])],
                              ["(bytes32,address,bool,string)"])
        if "0x" + found[0].hex() == uid:  # someone (or an earlier run) already registered exactly this schema
            record["register_tx"] = "already-registered"
        else:
            if not confirm(chain, "스키마 등록 거래를"):
                return 1
            record["register_tx"] = chain.send(key, SCHEMA_REGISTRY_ADDRESS, register_calldata(resolver))["transactionHash"]
        path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
        print(f"{OK} 스키마 {uid}\n  기록 {path}\n  {chain.spec['explorer']}/address/{resolver}")
        return 0

    d = load_deployment(chain)  # attest
    if not (a.ref and a.seller and a.payer and a.amount and a.score):
        sys.exit("--ref --seller --payer --amount --score 가 필요합니다")
    data = review_data(ref=a.ref, seller=a.seller, payer=a.payer, amount_usd=a.amount, score=a.score, reason=a.reason)
    calldata = attest_calldata(d["schema_uid"], a.seller, data)
    print(f"  리뷰: 결제 {a.ref} · 판매자 {a.seller} · 지불자 {a.payer} · {a.amount} USD · {a.score}점")
    if not confirm(chain, "리뷰 보증서 거래를"):
        return 1
    receipt = chain.send(key, EAS_ADDRESS, calldata)
    (uid,) = chain.call(d["resolver"], "reviewOf(bytes32)", ["bytes32"], [payment_ref(a.ref)], ["bytes32"])
    print(f"{OK} 보증서 0x{uid.hex()}\n  {chain.spec['explorer']}/tx/{receipt['transactionHash']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
