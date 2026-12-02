"""Wallets and EIP-712 signatures (payments on the HSP MCP rail and the market's own EIP-3009 transfers).

* ``sign_typed_data`` / ``typed_data_hash`` / ``recover_typed_data``: the wallet's EIP-712 signature over typed data
  whose uint fields may be decimal strings (as HSP's ``prepare_payment`` returns them);
* ``transfer_authorization``: an EIP-3009 ``TransferWithAuthorization`` for refunds and payouts, whose nonce binds
  the transfer's reference (so one authorization cannot be replayed for another purpose).
"""
from __future__ import annotations

from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .canonical import hash_canonical
from .util import now


def checksum(addr: str) -> str:
    return to_checksum_address(addr)


def new_wallet() -> tuple[str, str]:
    """Return (private_key_hex, checksum_address)."""
    acct = Account.create()
    return "0x" + bytes(acct.key).hex(), acct.address


def _reference_nonce(core: dict[str, Any]) -> str:
    """bytes32 nonce committing to the canonical JSON of ``core``."""
    return "0x" + hash_canonical(core)


_INT_FIELDS = {"chainId", "value", "validAfter", "validBefore", "nonce_uint", "amount", "deadline"}


def _for_signing(td: dict[str, Any]) -> dict[str, Any]:
    """Convert decimal-string uint256 fields back to ints for eth-account."""
    types = td["types"]

    def conv(type_name: str, value: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for f in types[type_name]:
            v = value[f["name"]]
            t = f["type"]
            if t.startswith("uint") or t.startswith("int"):
                out[f["name"]] = int(v)
            elif t in types:
                out[f["name"]] = conv(t, v)
            else:
                out[f["name"]] = v
        return out

    return {
        "types": types,
        "primaryType": td["primaryType"],
        "domain": conv("EIP712Domain", td["domain"]),
        "message": conv(td["primaryType"], td["message"]),
    }


def sign_typed_data(private_key_hex: str, td: dict[str, Any]) -> str:
    signable = encode_typed_data(full_message=_for_signing(td))
    signed = Account.sign_message(signable, private_key=private_key_hex)
    return "0x" + bytes(signed.signature).hex()


def typed_data_hash(td: dict[str, Any]) -> str:
    """The EIP-712 digest a signature over ``td`` commits to: keccak256(0x1901 ‖ domainSeparator ‖ hashStruct)."""
    signable = encode_typed_data(full_message=_for_signing(td))
    return "0x" + keccak(b"\x19\x01" + signable.header + signable.body).hex()


def recover_typed_data(td: dict[str, Any], signature: str) -> str:
    signable = encode_typed_data(full_message=_for_signing(td))
    return Account.recover_message(signable, signature=signature)


# ---------------------------------------------------------------- transfers
def transfer_authorization(token: dict[str, Any], frm: str, to: str, value_units: int, valid_seconds: int,
                           reference: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """EIP-3009 transfer authorisation (refunds / settlements). nonce binds ``reference``."""
    valid_before = int(now().timestamp()) + valid_seconds
    core = {"kind": "transfer", "from": checksum(frm), "to": checksum(to), "value": str(int(value_units)),
            "token": checksum(token["contract"]), "chain_id": int(token["chain_id"]), "reference": reference,
            "valid_before": str(valid_before)}
    nonce = _reference_nonce(core)
    auth = {"from": core["from"], "to": core["to"], "value": core["value"], "validAfter": "0",
            "validBefore": core["valid_before"], "nonce": nonce}
    td = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"},
            ],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"},
            ],
        },
        "primaryType": "TransferWithAuthorization",
        "domain": {"name": token.get("eip712_name") or token.get("coin", "Token"), "version": token.get("eip712_version") or "1",
                   "chainId": str(token["chain_id"]), "verifyingContract": core["token"]},
        "message": auth,
    }
    return auth, td
