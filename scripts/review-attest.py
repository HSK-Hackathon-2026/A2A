#!/usr/bin/env python3
"""Deploy the ReviewResolver and register the review schema in EAS.

    (cd contracts && forge build)                       # once: compile the contract
    .venv/bin/python scripts/review-attest.py plan      # read-only: deployer, balance, gas estimate
    .venv/bin/python scripts/review-attest.py deploy    # two transactions: deploy, then register the schema
    .venv/bin/python scripts/review-attest.py show --seller 0x… [--ref inv_…]

Reviews themselves are not written from here: a review is the buyer's, signed by the paying wallet
(scripts/a2a-buy.py review), vouched for and carried to the chain by the market.

The signing key is the gateway relayer's (the testnet gas wallet in hsp-gateway-sandbox/.secrets) unless
--key-file names another one; with --key-file the HSK_RELAYER_KEY environment variable is ignored. The signer
deploys the resolver and is its gate: the key the market vouches for payments with, and voids reviews with.
--owner names the address that may manage gates: on testnet it defaults to the signer, on mainnet it must be a
different address, and the relayer key is not accepted there.

Commands that send a transaction show what they send and ask for the network name to be typed back; without a
terminal they refuse. On a testnet --yes skips that question (for unattended test runs); on mainnet it is refused.
Mainnet needs --allow-mainnet. Results are kept in contracts/deployments/<network>.json,
written as soon as the contract is deployed, so a run that stopped before the schema was registered resumes.
"""
from __future__ import annotations

import argparse
import json
import os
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
from hsp_gateway.onchain import DEFAULT_RELAYER_KEY_FILE, load_relayer_key, relayer_key_file
from hspkit.attestation import (
    EAS_ADDRESS,
    REVIEW_NETWORKS,
    REVIEW_SCHEMA,
    SCHEMA_REGISTRY_ADDRESS,
    payment_ref,
    register_calldata,
    schema_uid,
)
from hspkit.attester import RESOLVER_VERSION

ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = ROOT / "contracts" / "out" / "ReviewResolver.sol" / "ReviewResolver.json"
NETWORKS: dict[str, dict[str, Any]] = REVIEW_NETWORKS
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

    def send(self, key: str, to: str | None, data: str, on_sent: Any = None) -> dict[str, Any]:
        """``on_sent(tx_hash)`` runs after signing and before the node is given the transaction."""
        sender = Account.from_key(key).address
        gas, price = self.estimate(sender, to, data)
        tx = {"chainId": self.spec["chain_id"], "nonce": int(self.rpc("eth_getTransactionCount", [sender, "pending"]), 16),
              "gas": gas * 12 // 10, "gasPrice": price, "value": 0, "data": data, **({"to": to} if to else {})}
        signed = Account.sign_transaction(tx, key)
        tx_hash = "0x" + bytes(signed.hash).hex()
        if on_sent is not None:  # before the node has it: a reply that never comes must not look like "not sent"
            on_sent(tx_hash)
        try:
            self.rpc("eth_sendRawTransaction", ["0x" + bytes(signed.raw_transaction).hex()])
        except RuntimeError as e:  # the node's own answer
            try:  # an error in the reply is not proof that nothing went out (a gateway in front of the node)
                there = self.rpc("eth_getTransactionByHash", [tx_hash])
            except Exception:  # noqa: BLE001
                sys.exit(f"{WARN} 거래 {tx_hash} 가 나갔는지 확인하지 못했습니다: {e}\n  다시 실행하면 이 거래의 결과부터 확인합니다")
            if "known" not in str(e).lower() and not there:  # "already known": it does have it
                if on_sent is not None:
                    on_sent(None)  # refused: nothing is out, so nothing is left to wait for
                sys.exit(f"{BAD} 노드가 거래를 받지 않았습니다: {e}")
        except Exception as e:  # noqa: BLE001  (sent or not is unknown from here)
            sys.exit(f"{WARN} 거래 {tx_hash} 를 보내는 중 답을 받지 못했습니다: {e}\n  나갔을 수 있습니다. 다시 실행하면 이 거래의 결과부터 확인합니다")
        print(f"  보냄 {tx_hash}")
        for _ in range(90):
            receipt = self.rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt:
                if int(receipt["status"], 16) != 1:
                    raise RuntimeError(f"거래가 실패했습니다: {tx_hash}")
                return receipt
            time.sleep(2)
        raise RuntimeError(f"영수증을 받지 못했습니다(아직 처리 중일 수 있음): {tx_hash}")


ASSUME_YES = False  # --yes: testnet only


def confirm(chain: Chain, what: str) -> bool:
    """On mainnet only the network name typed back in a terminal lets a transaction go out. On a testnet --yes
    stands in for that: the gas there is worth nothing, and tests have to run with nobody at the keyboard."""
    if ASSUME_YES and not chain.spec.get("mainnet"):
        print(f"  {what} 보냅니다 (--yes, {chain.name})")
        return True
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


def relayer_addresses() -> set[str]:
    """Addresses of the gateway's testnet relayer key: the one in the environment and the one in its file. A key
    file that exists but cannot be read stops the run, because it could not be compared."""
    found = set()
    if os.environ.get("HSK_RELAYER_KEY"):
        found.add(Account.from_key(os.environ["HSK_RELAYER_KEY"]).address)
    for path in {relayer_key_file(), Path(DEFAULT_RELAYER_KEY_FILE)}:  # the configured file and the usual place
        if path.exists():
            try:
                found.add(Account.from_key(json.loads(path.read_text(encoding="utf-8"))["key"]).address)
            except (OSError, ValueError, KeyError, TypeError):
                sys.exit(f"{BAD} relayer 키 파일을 읽을 수 없어 비교하지 못했습니다: {path}")
    return found


def signing_key(key_file: str | None, mainnet: bool) -> str:
    """With --key-file, that file and nothing else. Otherwise the gateway relayer key, which is testnet-only."""
    if key_file:
        path = Path(key_file)
        if not path.exists():
            sys.exit(f"{BAD} 키 파일이 없습니다: {path}")
        key = json.loads(path.read_text(encoding="utf-8"))["key"]
        if mainnet and Account.from_key(key).address in relayer_addresses():
            sys.exit(f"{BAD} 이 키는 게이트웨이 relayer(테스트용) 키와 같습니다. 메인넷에서는 전용 키를 쓰세요")
        return key
    if mainnet:
        sys.exit(f"{BAD} 메인넷에서는 게이트웨이 relayer 키를 쓰지 않습니다. --key-file 로 전용 키를 지정하세요")
    if not relayer_key_file().exists():
        sys.exit(f"{BAD} 키 파일이 없습니다: {relayer_key_file()}")
    return load_relayer_key(create=False)


def verify_deployment(chain: Chain, resolver: str, owner: str, gate: str) -> str:
    """Read the deployed contract back: it must be the one we meant to deploy."""
    (schema,) = chain.call(resolver, "SCHEMA()", [], [], ["string"])
    (eas,) = chain.call(resolver, "eas()", [], [], ["address"])
    (got_owner,) = chain.call(resolver, "owner()", [], [], ["address"])
    (uid,) = chain.call(resolver, "schemaUid()", [], [], ["bytes32"])
    (is_gate,) = chain.call(resolver, "isGate(address)", ["address"], [to_checksum_address(gate)], ["bool"])
    (version,) = chain.call(resolver, "version()", [], [], ["string"])
    expected = schema_uid(REVIEW_SCHEMA, resolver)
    if (schema != REVIEW_SCHEMA or not is_gate or version != RESOLVER_VERSION or to_checksum_address(eas) != to_checksum_address(EAS_ADDRESS)
            or to_checksum_address(got_owner) != to_checksum_address(owner) or "0x" + uid.hex() != expected):
        sys.exit(f"{BAD} 배포된 컨트랙트가 기대와 다릅니다 (schema/eas/owner/gate/version/schemaUid). 이 주소를 쓰지 마세요: {resolver}")
    return expected


def write_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")


def finish_deployment(chain: Chain, path: Path, record: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    resolver = to_checksum_address(receipt["contractAddress"])
    record.update({"resolver": resolver, "schema_uid": verify_deployment(chain, resolver, record["owner"], record["gate"])})
    write_record(path, record)
    print(f"{OK} ReviewResolver {resolver}")
    return record


def resume_deployment(chain: Chain, path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """An earlier run sent the deployment and stopped before its receipt. Find out what became of it: sending a
    second deployment would leave two contracts and pay the gas twice."""
    tx = record.get("deploy_tx")
    receipt = chain.rpc("eth_getTransactionReceipt", [tx]) if tx else None
    if not receipt:
        sys.exit(f"{WARN} 앞서 보낸 배포 거래 {tx} 가 아직 처리되지 않았습니다. 새로 배포하지 않습니다.\n"
                 f"  잠시 뒤 다시 실행하세요. 계속 이 상태면 탐색기에서 확인한 뒤 기록 파일을 옮기세요: {path}")
    if int(receipt["status"], 16) != 1:
        sys.exit(f"{BAD} 앞서 보낸 배포 거래가 실패했습니다: {tx}\n  기록 파일을 옮긴 뒤 다시 배포하세요: {path}")
    return finish_deployment(chain, path, record, receipt)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["plan", "deploy", "show"])
    ap.add_argument("--network", default="hashkey-testnet", choices=sorted(NETWORKS))
    ap.add_argument("--allow-mainnet", action="store_true")
    ap.add_argument("--yes", action="store_true", help="testnet only: send without typing the network name back")
    ap.add_argument("--key-file", help="JSON key file like the gateway relayer's (default: that file)")
    ap.add_argument("--owner", help="address that will manage gates (default on testnet: the signer)")
    ap.add_argument("--ref", help="show: payment reference, the market's invocation id (lower case)")
    ap.add_argument("--seller", help="show: a seller's payout address")
    a = ap.parse_args()
    chain = Chain(a.network)
    if a.yes and chain.spec.get("mainnet"):
        sys.exit(f"{BAD} --yes 는 테스트넷에서만 씁니다. 메인넷은 네트워크 이름을 직접 입력해야 나갑니다")
    global ASSUME_YES
    ASSUME_YES = a.yes
    if chain.spec.get("mainnet") and not a.allow_mainnet and a.command == "deploy":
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
            print(f"  결제 {a.ref}: 보증서 0x{uid.hex()}" + ("  (무효 처리됨)" if int.from_bytes(uid, "big") == 1 else ""))
        return 0

    mainnet = bool(chain.spec.get("mainnet"))
    key = signing_key(a.key_file, mainnet)
    me = Account.from_key(key).address
    owner = to_checksum_address(a.owner) if a.owner else me
    if mainnet and a.command in ("plan", "deploy") and owner == me:
        sys.exit(f"{BAD} 메인넷에서는 --owner 로 서명 키와 다른 주소를 지정하세요 (소유자 키와 보증 키를 분리)")
    balance = int(chain.rpc("eth_getBalance", [me, "latest"]), 16)
    print(f"{chain.name} (chain {chain.spec['chain_id']})  서명 주소 {me}  잔액 {balance / 1e18:.6f} HSK")

    if a.command in ("plan", "deploy"):
        path = deployment_file(chain)
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if record and record.get("register_tx"):
            sys.exit(f"{WARN} 이미 배포돼 있습니다: {record['resolver']} (기록 {path}). 새로 배포하려면 그 파일을 옮기세요")
        if record and not record.get("resolver") and not record.get("deploy_tx"):
            record = None  # an earlier run was refused by the node before anything went out
        if record and not record.get("resolver"):
            record = resume_deployment(chain, path, record)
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
            pending = {"network": chain.name, "chain_id": chain.spec["chain_id"], "resolver": None, "schema_uid": None,
                       "schema": REVIEW_SCHEMA, "eas": EAS_ADDRESS, "owner": owner, "gate": me,
                       "resolver_version": RESOLVER_VERSION, "deploy_tx": None, "register_tx": None}

            def sent(tx_hash: str) -> None:  # written before the wait: a run that dies here can be picked up again
                pending["deploy_tx"] = tx_hash
                write_record(path, pending)

            record = finish_deployment(chain, path, pending, chain.send(key, None, code, on_sent=sent))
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
        write_record(path, record)
        print(f"{OK} 스키마 {uid}\n  기록 {path}\n  {chain.spec['explorer']}/address/{resolver}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
