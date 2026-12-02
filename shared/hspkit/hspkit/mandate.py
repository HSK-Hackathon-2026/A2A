"""AP2 Payment Mandate for HSP + wallet signatures (EIP-712).

The payer's wallet produces ONE EIP-712 signature that authorises the on-chain
transfer *and* binds it to the Payment Mandate:

* USDC (``eip3009``): ``TransferWithAuthorization(from,to,value,validAfter,validBefore,nonce)``
* USDT (``permit2``): ``PermitWitnessTransferFrom`` with witness ``PaymentWitness(to, mandateHash)``

``nonce`` (resp. ``mandateHash``) = ``sha256(canonicalJSON(mandate_core))`` where
``mandate_core`` pins payment_mandate_id (=ID2), cart_mandate_id (ID1), cart_hash,
request_id (ID5), flow_id (ID3), payer, payee, token, chain and value. The gateway
recomputes the core from the Cart Mandate it stored, so a signature can never be
replayed for another cart, amount or payee.
"""
from __future__ import annotations

from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .canonical import fmt_amount, hash_canonical, to_units
from .networks import PERMIT2_ADDRESS, X402_METHOD
from .util import iso_now, new_id, now, parse_iso


class MandateError(ValueError):
    pass


def checksum(addr: str) -> str:
    return to_checksum_address(addr)


def new_wallet() -> tuple[str, str]:
    """Return (private_key_hex, checksum_address)."""
    acct = Account.create()
    return "0x" + bytes(acct.key).hex(), acct.address


def address_of(private_key_hex: str) -> str:
    return Account.from_key(private_key_hex).address


def _cart_expiry_ts(flow: dict[str, Any]) -> int:
    exp = parse_iso(flow["cart_mandate"]["contents"].get("cart_expiry"))
    if exp is None:
        raise MandateError("cart has no cart_expiry")
    return int(exp.timestamp())


def mandate_core(flow: dict[str, Any], method_index: int, payer: str, request_id: str,
                 valid_before: int, valid_after: int = 0) -> dict[str, Any]:
    contents = flow["cart_mandate"]["contents"]
    try:
        opt = flow["options"][method_index]
    except (IndexError, KeyError) as e:
        raise MandateError(f"invalid method_index {method_index}") from e
    return {
        "payment_mandate_id": contents["payment_request"]["details"]["id"],
        "cart_mandate_id": contents["id"],
        "cart_hash": hash_canonical(contents),
        "request_id": request_id,
        "flow_id": flow["flow_id"],
        "payer": checksum(payer),
        "pay_to": checksum(opt["pay_to"]),
        "network": opt["network"],
        "chain_id": int(opt["chain_id"]),
        "token": checksum(opt["contract"]),
        "coin": opt["coin"],
        "value": str(to_units(opt["amount_due"], int(opt["decimals"]))),
        "valid_after": str(int(valid_after)),
        "valid_before": str(int(valid_before)),
    }


def mandate_hash(core: dict[str, Any]) -> str:
    return "0x" + hash_canonical(core)


def typed_data(core: dict[str, Any], option: dict[str, Any], facilitator: str | None = None) -> dict[str, Any]:
    """EIP-712 typed data (JSON-safe: big ints as decimal strings)."""
    nonce = mandate_hash(core)
    if option["protocol"] == "eip3009":
        eip = option.get("eip712") or {}
        return {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "TransferWithAuthorization": [
                    {"name": "from", "type": "address"},
                    {"name": "to", "type": "address"},
                    {"name": "value", "type": "uint256"},
                    {"name": "validAfter", "type": "uint256"},
                    {"name": "validBefore", "type": "uint256"},
                    {"name": "nonce", "type": "bytes32"},
                ],
            },
            "primaryType": "TransferWithAuthorization",
            "domain": {
                "name": eip.get("name", "USD Coin"),
                "version": eip.get("version", "2"),
                "chainId": str(core["chain_id"]),
                "verifyingContract": core["token"],
            },
            "message": {
                "from": core["payer"],
                "to": core["pay_to"],
                "value": core["value"],
                "validAfter": core["valid_after"],
                "validBefore": core["valid_before"],
                "nonce": nonce,
            },
        }
    if option["protocol"] == "permit2":
        if not facilitator:
            raise MandateError("permit2 requires the gateway facilitator (spender) address")
        return {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "PermitWitnessTransferFrom": [
                    {"name": "permitted", "type": "TokenPermissions"},
                    {"name": "spender", "type": "address"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                    {"name": "witness", "type": "PaymentWitness"},
                ],
                "TokenPermissions": [
                    {"name": "token", "type": "address"},
                    {"name": "amount", "type": "uint256"},
                ],
                "PaymentWitness": [
                    {"name": "to", "type": "address"},
                    {"name": "mandateHash", "type": "bytes32"},
                ],
            },
            "primaryType": "PermitWitnessTransferFrom",
            "domain": {"name": "Permit2", "chainId": str(core["chain_id"]), "verifyingContract": PERMIT2_ADDRESS},
            "message": {
                "permitted": {"token": core["token"], "amount": core["value"]},
                "spender": checksum(facilitator),
                "nonce": str(int(nonce, 16)),
                "deadline": core["valid_before"],
                "witness": {"to": core["pay_to"], "mandateHash": nonce},
            },
        }
    raise MandateError(f"unsupported protocol {option['protocol']}")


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


def build_payment_mandate(flow: dict[str, Any], method_index: int, payer: str, *,
                          valid_seconds: int = 300, request_id: str | None = None) -> dict[str, Any]:
    """Build an unsigned Payment Mandate + typed data for ``flow`` (gateway flow document)."""
    contents = flow["cart_mandate"]["contents"]
    opt = flow["options"][method_index]
    valid_before = min(int(now().timestamp()) + int(valid_seconds), _cart_expiry_ts(flow))
    rid = request_id or new_id("req")
    core = mandate_core(flow, method_index, payer, rid, valid_before)
    td = typed_data(core, opt, flow.get("facilitator"))
    if opt["protocol"] == "eip3009":
        authorization = {
            "from": core["payer"], "to": core["pay_to"], "value": core["value"],
            "validAfter": core["valid_after"], "validBefore": core["valid_before"], "nonce": mandate_hash(core),
        }
    else:
        authorization = {
            "permitted": {"token": core["token"], "amount": core["value"]},
            "spender": checksum(flow["facilitator"]), "nonce": str(int(mandate_hash(core), 16)),
            "deadline": core["valid_before"], "witness": {"to": core["pay_to"], "mandateHash": mandate_hash(core)},
        }
    contents_pm = {
        "payment_mandate_id": core["payment_mandate_id"],
        "payment_details_id": core["payment_mandate_id"],
        "cart_mandate_id": core["cart_mandate_id"],
        "cart_hash": core["cart_hash"],
        "payment_details_total": {"label": "Amount due", "amount": {"currency": "USD", "value": fmt_amount(opt["amount_due"])}},
        "payment_response": {
            "request_id": rid,
            "method_name": X402_METHOD,
            "payer_address": core["payer"],
            "details": {
                "x402Version": 2,
                "scheme": "exact",
                "network": core["network"],
                "chain_id": core["chain_id"],
                "method_index": method_index,
                "protocol": opt["protocol"],
                "payload": {"signature": None, "authorization": authorization},
            },
        },
        "merchant_agent": contents.get("merchant_name"),
        "mandate_core": core,
        "timestamp": iso_now(),
    }
    return {"payment_mandate_contents": contents_pm, "typed_data": td, "mandate_hash": mandate_hash(core)}


def attach_signature(unsigned: dict[str, Any], signature: str) -> dict[str, Any]:
    pm = unsigned["payment_mandate_contents"]
    pm["payment_response"]["details"]["payload"]["signature"] = signature
    return {"payment_mandate_contents": pm, "user_authorization": signature}


def verify_payment_mandate(flow: dict[str, Any], payment_mandate: dict[str, Any], *,
                           at: int | None = None) -> dict[str, Any]:
    """Gateway-side verification. Returns the verified core; raises MandateError."""
    try:
        pm = payment_mandate["payment_mandate_contents"]
        resp = pm["payment_response"]
        det = resp["details"]
        signature = det["payload"]["signature"] or payment_mandate.get("user_authorization")
        method_index = int(det.get("method_index", 0))
        sub_core = pm["mandate_core"]
    except (KeyError, TypeError, ValueError) as e:
        raise MandateError(f"malformed payment mandate: {e}") from e
    if not signature:
        raise MandateError("missing wallet signature")
    if resp.get("method_name", "").rstrip("/") != X402_METHOD.rstrip("/"):
        raise MandateError("unsupported method_name")
    if det.get("x402Version") != 2:
        raise MandateError("x402Version must be 2")
    expected = mandate_core(flow, method_index, sub_core["payer"], sub_core["request_id"],
                            int(sub_core["valid_before"]), int(sub_core["valid_after"]))
    if expected != sub_core:
        diff = [k for k in expected if expected.get(k) != sub_core.get(k)]
        raise MandateError(f"mandate does not match cart: {', '.join(diff)}")
    if pm.get("payment_mandate_id") != expected["payment_mandate_id"]:
        raise MandateError("payment_mandate_id must equal payment_request_id")
    if pm.get("cart_hash") != expected["cart_hash"]:
        raise MandateError("cart_hash mismatch")
    t = int(at if at is not None else now().timestamp())
    if t >= int(expected["valid_before"]):
        raise MandateError("authorization expired (validBefore)")
    if t < int(expected["valid_after"]):
        raise MandateError("authorization not yet valid")
    opt = flow["options"][method_index]
    td = typed_data(expected, opt, flow.get("facilitator"))
    try:
        signer = recover_typed_data(td, signature)
    except Exception as e:  # noqa: BLE001
        raise MandateError(f"bad signature: {e}") from e
    if signer.lower() != expected["payer"].lower():
        raise MandateError("signature does not match payer")
    return expected


# ---------------------------------------------------------------- transfers
def transfer_authorization(token: dict[str, Any], frm: str, to: str, value_units: int, valid_seconds: int,
                           reference: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """EIP-3009 transfer authorisation (refunds / settlements). nonce binds ``reference``."""
    valid_before = int(now().timestamp()) + valid_seconds
    core = {"kind": "transfer", "from": checksum(frm), "to": checksum(to), "value": str(int(value_units)),
            "token": checksum(token["contract"]), "chain_id": int(token["chain_id"]), "reference": reference,
            "valid_before": str(valid_before)}
    nonce = mandate_hash(core)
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
