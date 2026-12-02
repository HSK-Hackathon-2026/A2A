"""Recipient address check — checks a recipient address before you send or sign.

Input
  address   the address to check (0x + 40 hex characters)
  known     (optional) addresses you know. Used to find look-alikes: an address whose first and last 4
            characters match a known one while the middle differs.
  blocklist (optional) addresses you must not send to.
Output
  verdict   ok | caution | danger
  checksum  EIP-55 form (the canonical mixed-case spelling)
  findings  [{code, level, detail}]

The verdict comes from the input alone (no network). EIP-55 uses Keccak-256, and the standard library's sha3_256
pads differently, so Keccak-256 is implemented below.
"""
import re

_RC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000, 0x000000000000808B,
       0x0000000080000001, 0x8000000080008081, 0x8000000000008009, 0x000000000000008A, 0x0000000000000088,
       0x0000000080008009, 0x000000008000000A, 0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
       0x8000000000008003, 0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
       0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]
_MASK = (1 << 64) - 1
ZERO = "0x" + "0" * 40
SYSTEM = {
    "0x000000000022d473030f116ddee9f6b43ac78ba3": "Permit2 contract",
    "0x4200000000000000000000000000000000000021": "EAS contract (OP Stack predeploy)",
    "0x4200000000000000000000000000000000000020": "EAS SchemaRegistry (OP Stack predeploy)",
    "0x4200000000000000000000000000000000000006": "WETH / wrapped token (OP Stack predeploy)",
}


def _rol(x, n):
    return ((x << n) | (x >> (64 - n))) & _MASK if n else x


def keccak256(data):
    rate = 136
    pad = rate - len(data) % rate
    msg = bytearray(data) + (b"\x81" if pad == 1 else b"\x01" + b"\x00" * (pad - 2) + b"\x80")
    a = [[0] * 5 for _ in range(5)]
    for off in range(0, len(msg), rate):
        block = msg[off:off + rate]
        for i in range(rate // 8):
            a[i % 5][i // 5] ^= int.from_bytes(block[8 * i:8 * i + 8], "little")
        for rc in _RC:
            c = [a[x][0] ^ a[x][1] ^ a[x][2] ^ a[x][3] ^ a[x][4] for x in range(5)]
            d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
            a = [[a[x][y] ^ d[x] for y in range(5)] for x in range(5)]
            b = [[0] * 5 for _ in range(5)]
            for x in range(5):
                for y in range(5):
                    b[y][(2 * x + 3 * y) % 5] = _rol(a[x][y], _ROT[x][y])
            a = [[b[x][y] ^ ((~b[(x + 1) % 5][y]) & b[(x + 2) % 5][y]) for y in range(5)] for x in range(5)]
            a[0][0] ^= rc
    return b"".join(a[i % 5][i // 5].to_bytes(8, "little") for i in range(4))


def to_checksum(address):
    body = address[2:].lower()
    digest = keccak256(body.encode("ascii")).hex()
    return "0x" + "".join(ch.upper() if ch.isalpha() and int(digest[i], 16) >= 8 else ch for i, ch in enumerate(body))


def _is_address(value):
    return isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", value) is not None


def run(input):
    address = input.get("address")
    if not _is_address(address):
        return {"verdict": "danger", "checksum": None, "findings": [
            {"code": "NOT_AN_ADDRESS", "level": "danger", "detail": "Not 0x followed by 40 hex characters"}]}
    for name in ("known", "blocklist"):
        if input.get(name) is not None and not isinstance(input.get(name), list):
            return {"verdict": "danger", "checksum": None, "findings": [
                {"code": "BAD_INPUT", "level": "danger", "detail": name + " must be an array of addresses"}]}
    low, checksum, findings = address.lower(), to_checksum(address), []
    body = address[2:]
    if body != body.lower() and body != body.upper() and address != checksum:
        findings.append({"code": "CHECKSUM_MISMATCH", "level": "danger",
                         "detail": "The letter case does not match EIP-55. A character may have been changed. "
                                   "Canonical form: " + checksum})
    elif address != checksum:
        findings.append({"code": "NO_CHECKSUM", "level": "info",
                         "detail": "No EIP-55 checksum casing. Canonical form: " + checksum})
    if low == ZERO:
        findings.append({"code": "ZERO_ADDRESS", "level": "danger",
                         "detail": "The zero address. Money sent there cannot be recovered"})
    elif low.endswith("dead") and low.count("0") >= 32:
        findings.append({"code": "BURN_ADDRESS", "level": "danger", "detail": "An address used for burning tokens"})
    elif int(low, 16) <= 0xFFFF:
        findings.append({"code": "PRECOMPILE", "level": "danger",
                         "detail": "In the range reserved for system addresses"})
    if low in SYSTEM:
        findings.append({"code": "SYSTEM_CONTRACT", "level": "caution",
                         "detail": "This address is the " + SYSTEM[low]
                                   + ". Check that it really is the address of whoever is being paid"})
    blocked = [b.lower() for b in input.get("blocklist") or [] if _is_address(b)]
    if low in blocked:
        findings.append({"code": "BLOCKLISTED", "level": "danger",
                         "detail": "On the list of addresses you must not send to"})
    known = [k.lower() for k in input.get("known") or [] if _is_address(k)]
    if low in known:
        findings.append({"code": "KNOWN", "level": "info", "detail": "On the list of known addresses"})
    else:
        for k in known:
            if k[2:6] == low[2:6] and k[-4:] == low[-4:]:
                findings.append({"code": "LOOKALIKE", "level": "danger",
                                 "detail": "Matches the known address " + to_checksum(k) + " only in the first and "
                                           "last 4 characters. Address poisoning is suspected"})
    levels = {f["level"] for f in findings}
    verdict = "danger" if "danger" in levels else "caution" if "caution" in levels else "ok"
    return {"verdict": verdict, "checksum": checksum, "findings": findings}
