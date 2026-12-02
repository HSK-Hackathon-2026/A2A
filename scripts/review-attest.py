#!/usr/bin/env python3
"""Deploy the ReviewResolver and register the review schema in EAS.

    (cd contracts && forge build)                       # once: compile the contract
    .venv/bin/python scripts/review-attest.py plan      # read-only: deployer, balance, gas estimate
    .venv/bin/python scripts/review-attest.py plan --from 0x…   # the same without a key file (estimate only)
    .venv/bin/python scripts/review-attest.py deploy    # two transactions: deploy, then register the schema
    .venv/bin/python scripts/review-attest.py show --seller 0x… [--ref inv_…]
    .venv/bin/python scripts/review-attest.py set-gate 0x… [--remove]   # the owner registers or removes a gate

Reviews themselves are not written from here: a review is the buyer's, signed by the paying wallet
(scripts/a2a-buy.py review), vouched for and carried to the chain by the market.

The signing key comes from --key-file, else from REVIEW_ATTESTER_KEY_FILE (a JSON file {"address", "key"}, the
same file the market vouches with). Without either, commands that send a transaction stop; plan still estimates
the gas for the address given with --from. The signer deploys the resolver and is its gate: the key the market
vouches for payments with, and voids reviews with. --owner names the address that may manage gates (set-gate):
on testnet it defaults to the signer, on mainnet it must be a different address, and a key that is an owner or a
gate of a testnet deployment is not accepted there (use a dedicated key).

Commands that send a transaction show what they send and ask for the network name to be typed back; without a
terminal they refuse. On a testnet --yes skips that question (for unattended test runs); on mainnet it is refused.
Mainnet needs --allow-mainnet for deploy and set-gate. Results are kept in contracts/deployments/<network>.json,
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
from hspkit.chain import ChainError, read_key_file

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
                sys.exit(f"{WARN} Could not find out whether transaction {tx_hash} went out: {e}\n"
                         f"  Run again and the outcome of this transaction is checked first")
            if "known" not in str(e).lower() and not there:  # "already known": it does have it
                if on_sent is not None:
                    on_sent(None)  # refused: nothing is out, so nothing is left to wait for
                sys.exit(f"{BAD} The node did not take the transaction: {e}")
        except Exception as e:  # noqa: BLE001  (sent or not is unknown from here)
            sys.exit(f"{WARN} No reply while sending transaction {tx_hash}: {e}\n"
                     f"  It may have gone out. Run again and the outcome of this transaction is checked first")
        print(f"  sent {tx_hash}")
        for _ in range(90):
            receipt = self.rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt:
                if int(receipt["status"], 16) != 1:
                    raise RuntimeError(f"The transaction failed: {tx_hash}")
                return receipt
            time.sleep(2)
        raise RuntimeError(f"No receipt in time (the transaction may still go through): {tx_hash}")


ASSUME_YES = False  # --yes: testnet only


def confirm(chain: Chain, what: str) -> bool:
    """On mainnet only the network name typed back in a terminal lets a transaction go out. On a testnet --yes
    stands in for that: the gas there is worth nothing, and tests have to run with nobody at the keyboard."""
    if ASSUME_YES and not chain.spec.get("mainnet"):
        print(f"  Sending {what} (--yes, {chain.name})")
        return True
    if not sys.stdin.isatty():
        print(f"{BAD} Not sending {what}: this is not a terminal")
        return False
    try:
        return input(f"To send {what}, type the network name {chain.name}: ").strip() == chain.name
    except EOFError:
        return False


def deployment_file(chain: Chain) -> Path:
    return ROOT / "contracts" / "deployments" / f"{chain.name}.json"


def load_deployment(chain: Chain) -> dict[str, Any]:
    path = deployment_file(chain)
    if not path.exists():
        sys.exit(f"{BAD} No deployment record yet: {path}  (run deploy first)")
    return json.loads(path.read_text(encoding="utf-8"))


def creation_code(owner: str, attester: str) -> str:
    if shutil.which("forge"):  # never deploy a build that is older than the source
        built = subprocess.run(["forge", "build", "--offline"], cwd=ROOT / "contracts", capture_output=True, text=True)
        if built.returncode != 0:
            sys.exit(f"{BAD} forge build failed:\n{built.stderr[-800:]}")
    if not ARTIFACT.exists():
        sys.exit(f"{BAD} No compiled contract. Run (cd contracts && forge build) first")
    bytecode = json.loads(ARTIFACT.read_text(encoding="utf-8"))["bytecode"]["object"]
    return bytecode + encode(["address", "address", "address"], [EAS_ADDRESS, owner, attester]).hex()


def testnet_addresses() -> set[str]:
    """Owners and gates of the testnet deployments: keys that have been used for testing. A record that exists but
    cannot be read stops the run, because it could not be compared."""
    found = set()
    for path in sorted((ROOT / "contracts" / "deployments").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sys.exit(f"{BAD} The deployment record cannot be read, so the keys could not be compared: {path}")
        if isinstance(record, dict) and not NETWORKS.get(str(record.get("network")), {}).get("mainnet"):
            found.update(to_checksum_address(record[k]) for k in ("owner", "gate") if record.get(k))
    return found


def key_source(key_file: str | None) -> tuple[Path | None, str]:
    """--key-file first, then REVIEW_ATTESTER_KEY_FILE (the market's vouching key). (None, "") when neither is set."""
    if key_file:
        return Path(key_file).expanduser(), "--key-file"
    env = (os.environ.get("REVIEW_ATTESTER_KEY_FILE") or "").strip()
    return (Path(env).expanduser(), "REVIEW_ATTESTER_KEY_FILE") if env else (None, "")


def signing_key(path: Path, source: str, mainnet: bool) -> str:
    """The key of ``path`` (``{"address", "key"}``; the two halves must agree). On mainnet it must be a dedicated key."""
    if not path.exists():
        sys.exit(f"{BAD} Key file not found: {path} ({source})")
    try:
        key = read_key_file(path)
    except ChainError as e:
        sys.exit(f"{BAD} {e}")
    if mainnet and Account.from_key(key).address in testnet_addresses():
        sys.exit(f"{BAD} This key is an owner or gate of a testnet deployment. Use a dedicated key on mainnet")
    return key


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
        sys.exit(f"{BAD} The deployed contract is not the expected one (schema/eas/owner/gate/version/schemaUid). "
                 f"Do not use this address: {resolver}")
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
        sys.exit(f"{WARN} The deployment transaction sent earlier ({tx}) has not been processed yet. Nothing new is deployed.\n"
                 f"  Run again in a moment. If it stays like this, check it in the explorer, then move the record file away: {path}")
    if int(receipt["status"], 16) != 1:
        sys.exit(f"{BAD} The deployment transaction sent earlier failed: {tx}\n  Move the record file away and deploy again: {path}")
    return finish_deployment(chain, path, record, receipt)


def common_options(p: argparse.ArgumentParser, suppress: bool) -> None:
    """Accepted before and after the command. After it, only what is given overrides (SUPPRESS)."""
    def d(value: Any) -> Any:
        return argparse.SUPPRESS if suppress else value
    p.add_argument("--network", default=d("hashkey-testnet"), choices=sorted(NETWORKS))
    p.add_argument("--allow-mainnet", action="store_true", default=d(False))
    p.add_argument("--yes", action="store_true", default=d(False), help="testnet only: send without typing the network name back")
    p.add_argument("--key-file", default=d(None), help="JSON key file {address, key} (default: REVIEW_ATTESTER_KEY_FILE)")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(ap, suppress=False)
    sub = ap.add_subparsers(dest="command", required=True, metavar="{plan,deploy,show,set-gate}")
    owner_help = "address that will manage gates (default on testnet: the signer)"
    p = sub.add_parser("plan", help="read-only: signer, balance, gas estimate of the deployment")
    p.add_argument("--owner", help=owner_help)
    p.add_argument("--from", dest="sender", metavar="ADDRESS", help="estimate for this address when no key file is given")
    p = sub.add_parser("deploy", help="deploy the resolver, then register the schema (two transactions)")
    p.add_argument("--owner", help=owner_help)
    p = sub.add_parser("show", help="the deployment, and a seller's record or a payment's review")
    p.add_argument("--ref", help="payment reference, the market's invocation id (lower case)")
    p.add_argument("--seller", help="a seller's payout address")
    p = sub.add_parser("set-gate", help="the resolver's owner registers (or removes) a key that vouches for reviews",
                       description="Send setGate(ADDRESS, true), or false with --remove, from the resolver's owner key.")
    p.add_argument("address", metavar="ADDRESS", help="the gate's address")
    p.add_argument("--remove", action="store_true", help="remove the gate instead of registering it")
    for p in sub.choices.values():
        common_options(p, suppress=True)
    a = ap.parse_args()
    for name in ("owner", "sender", "ref", "seller", "address"):
        setattr(a, name, getattr(a, name, None))
    a.remove = getattr(a, "remove", False)
    return a


def set_gate(chain: Chain, key: str, me: str, address: str, remove: bool) -> int:
    d = load_deployment(chain)
    resolver, allowed = to_checksum_address(d["resolver"]), not remove
    gate = to_checksum_address(address)
    (owner,) = chain.call(resolver, "owner()", [], [], ["address"])
    if to_checksum_address(owner) != me:
        sys.exit(f"{BAD} Only the resolver's owner {to_checksum_address(owner)} can change gates. The signing key is {me}")
    if chain.spec.get("mainnet") and allowed and gate == me:
        sys.exit(f"{BAD} On mainnet the owner key is not a gate as well (the owner key and the gate key are kept apart)")
    (now,) = chain.call(resolver, "isGate(address)", ["address"], [gate], ["bool"])
    if bool(now) == allowed:
        print(f"{OK} {gate} is {'already a registered gate' if allowed else 'not a gate'}: nothing to send")
        return 0
    data = "0x" + (keccak(text="setGate(address,bool)")[:4] + encode(["address", "bool"], [gate, allowed])).hex()
    gas, price = chain.estimate(me, resolver, data)
    print(f"  transaction  to {resolver} (ReviewResolver)\n"
          f"               setGate({gate}, {str(allowed).lower()})  — {'register' if allowed else 'remove'} the gate\n"
          f"               from {me}, data {data}\n"
          f"               estimated gas {gas:,} × {price / 1e9:.4f} gwei ≈ {gas * 12 // 10 * price / 1e18:.6f} HSK")
    if not confirm(chain, f"the setGate transaction ({'register' if allowed else 'remove'} {gate})"):
        return 1
    receipt = chain.send(key, resolver, data)
    (after,) = chain.call(resolver, "isGate(address)", ["address"], [gate], ["bool"])
    if bool(after) != allowed:
        sys.exit(f"{BAD} The transaction went through but isGate({gate}) is still {bool(after)}: {receipt['transactionHash']}")
    print(f"{OK} {gate} {'is a registered gate' if allowed else 'is no longer a gate'}\n"
          f"  {chain.spec['explorer']}/tx/{receipt['transactionHash']}")
    return 0


def main() -> int:
    a = parse_args()
    chain = Chain(a.network)
    if a.yes and chain.spec.get("mainnet"):
        sys.exit(f"{BAD} --yes is for testnets only. On mainnet nothing goes out until the network name is typed in")
    global ASSUME_YES
    ASSUME_YES = a.yes
    if chain.spec.get("mainnet") and not a.allow_mainnet and a.command in ("deploy", "set-gate"):
        sys.exit(f"{BAD} Mainnet needs --allow-mainnet. Real HSK is spent on gas")

    if a.command == "show":
        d = load_deployment(chain)
        seller = to_checksum_address(a.seller) if a.seller else None
        print(f"{chain.name}  resolver {d['resolver']}  schema {d['schema_uid']}")
        if seller:
            (count,) = chain.call(d["resolver"], "reviewCount(address)", ["address"], [seller], ["uint64"])
            (avg,) = chain.call(d["resolver"], "averageTimes100(address)", ["address"], [seller], ["uint256"])
            print(f"  seller {seller}: reviews {count}, average {avg / 100:.2f}")
        if a.ref:
            (uid,) = chain.call(d["resolver"], "reviewOf(bytes32)", ["bytes32"], [payment_ref(a.ref)], ["bytes32"])
            print(f"  payment {a.ref}: attestation 0x{uid.hex()}" + ("  (voided)" if int.from_bytes(uid, "big") == 1 else ""))
        return 0

    mainnet = bool(chain.spec.get("mainnet"))
    path, source = key_source(a.key_file)
    key: str | None = None
    if path is not None:
        key = signing_key(path, source, mainnet)
        me = Account.from_key(key).address
        if a.sender and to_checksum_address(a.sender) != me:
            sys.exit(f"{BAD} --from {to_checksum_address(a.sender)} is not the signing key's address {me} ({source})")
    elif a.command == "plan" and a.sender:
        me = to_checksum_address(a.sender)  # an estimate needs a sender, not a key
    else:
        sys.exit(f"{BAD} No signing key: name a key file {{\"address\", \"key\"}} with --key-file or REVIEW_ATTESTER_KEY_FILE"
                 + (", or give plan an address with --from" if a.command == "plan" else ""))
    if a.command == "set-gate":
        assert key is not None
        balance = int(chain.rpc("eth_getBalance", [me, "latest"]), 16)
        print(f"{chain.name} (chain {chain.spec['chain_id']})  signer {me}  balance {balance / 1e18:.6f} HSK")
        return set_gate(chain, key, me, a.address, a.remove)
    owner = to_checksum_address(a.owner) if a.owner else me
    if mainnet and a.command in ("plan", "deploy") and owner == me:
        sys.exit(f"{BAD} On mainnet, name an address other than the signing key with --owner (the owner key and the gate key "
                 f"are kept apart)")
    balance = int(chain.rpc("eth_getBalance", [me, "latest"]), 16)
    print(f"{chain.name} (chain {chain.spec['chain_id']})  signer {me}  balance {balance / 1e18:.6f} HSK"
          + ("  (--from: no key, estimate only)" if key is None else ""))

    if a.command in ("plan", "deploy"):
        path = deployment_file(chain)
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if record and record.get("register_tx"):
            sys.exit(f"{WARN} Already deployed: {record['resolver']} (record {path}). To deploy anew, move that file away")
        if record and not record.get("resolver") and not record.get("deploy_tx"):
            record = None  # an earlier run was refused by the node before anything went out
        if record and not record.get("resolver"):
            record = resume_deployment(chain, path, record)
        print(f"  owner {owner}" + ("  (same as the signing key: recommended on testnets only)" if owner == me else ""))
        if record is None:
            code = creation_code(owner, me)
            gas, price = chain.estimate(me, None, code)
            need = gas * 12 // 10 * price
            print(f"  estimated deployment gas {gas:,} × {price / 1e9:.4f} gwei ≈ {need / 1e18:.6f} HSK (registering the schema takes far less)")
            if a.command == "plan":
                print(f"  {OK if balance > need * 2 else WARN} the balance {'is enough' if balance > need * 2 else 'is too low: get HSK from the faucet'}")
                return 0
            if not confirm(chain, "the contract deployment transaction"):
                return 1
            assert key is not None  # only plan runs without a key, and it returned above
            pending = {"network": chain.name, "chain_id": chain.spec["chain_id"], "resolver": None, "schema_uid": None,
                       "schema": REVIEW_SCHEMA, "eas": EAS_ADDRESS, "owner": owner, "gate": me,
                       "resolver_version": RESOLVER_VERSION, "deploy_tx": None, "register_tx": None}

            def sent(tx_hash: str) -> None:  # written before the wait: a run that dies here can be picked up again
                pending["deploy_tx"] = tx_hash
                write_record(path, pending)

            record = finish_deployment(chain, path, pending, chain.send(key, None, code, on_sent=sent))
        elif a.command == "plan":
            print(f"  {WARN} The contract is deployed and the schema is still to be registered: {record['resolver']}. Run deploy again to go on")
            return 0
        resolver, uid = record["resolver"], record["schema_uid"]
        (found,) = chain.call(SCHEMA_REGISTRY_ADDRESS, "getSchema(bytes32)", ["bytes32"], [bytes.fromhex(uid[2:])],
                              ["(bytes32,address,bool,string)"])
        if "0x" + found[0].hex() == uid:  # someone (or an earlier run) already registered exactly this schema
            record["register_tx"] = "already-registered"
        else:
            if not confirm(chain, "the schema registration transaction"):
                return 1
            assert key is not None
            record["register_tx"] = chain.send(key, SCHEMA_REGISTRY_ADDRESS, register_calldata(resolver))["transactionHash"]
        write_record(path, record)
        print(f"{OK} schema {uid}\n  record {path}\n  {chain.spec['explorer']}/address/{resolver}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
