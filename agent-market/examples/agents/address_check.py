"""받는 주소 점검 — 송금·서명 전에 받는 주소를 확인한다.

입력
  address   점검할 주소 (0x + 16진수 40자)
  known     (선택) 내가 아는 주소 목록. 앞뒤 4자리만 같고 가운데가 다른 주소(닮은꼴)를 찾는다.
  blocklist (선택) 보내면 안 되는 주소 목록.
출력
  verdict   ok | caution | danger
  checksum  EIP-55 표기 (대소문자 섞인 정식 표기)
  findings  [{code, level, detail}]

판정은 입력만으로 정해진다(네트워크 없음). EIP-55 는 Keccak-256 을 쓰는데 표준 라이브러리의 sha3_256 은
패딩이 달라서, 아래에 Keccak-256 을 직접 구현했다.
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
    "0x000000000022d473030f116ddee9f6b43ac78ba3": "Permit2 컨트랙트",
    "0x4200000000000000000000000000000000000021": "EAS 컨트랙트(OP Stack 기본 배포)",
    "0x4200000000000000000000000000000000000020": "EAS SchemaRegistry(OP Stack 기본 배포)",
    "0x4200000000000000000000000000000000000006": "WETH/래핑 토큰(OP Stack 기본 배포)",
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
            {"code": "NOT_AN_ADDRESS", "level": "danger", "detail": "0x 로 시작하는 16진수 40자가 아닙니다"}]}
    for name in ("known", "blocklist"):
        if input.get(name) is not None and not isinstance(input.get(name), list):
            return {"verdict": "danger", "checksum": None, "findings": [
                {"code": "BAD_INPUT", "level": "danger", "detail": name + " 는 주소 배열이어야 합니다"}]}
    low, checksum, findings = address.lower(), to_checksum(address), []
    body = address[2:]
    if body != body.lower() and body != body.upper() and address != checksum:
        findings.append({"code": "CHECKSUM_MISMATCH", "level": "danger",
                         "detail": "대소문자 표기가 EIP-55 와 맞지 않습니다. 글자가 바뀌었을 수 있습니다: " + checksum})
    elif address != checksum:
        findings.append({"code": "NO_CHECKSUM", "level": "info",
                         "detail": "대소문자 검증 표기가 없습니다. 정식 표기: " + checksum})
    if low == ZERO:
        findings.append({"code": "ZERO_ADDRESS", "level": "danger", "detail": "0 주소입니다. 보낸 돈은 되찾을 수 없습니다"})
    elif low.endswith("dead") and low.count("0") >= 32:
        findings.append({"code": "BURN_ADDRESS", "level": "danger", "detail": "소각용으로 쓰이는 주소입니다"})
    elif int(low, 16) <= 0xFFFF:
        findings.append({"code": "PRECOMPILE", "level": "danger", "detail": "시스템 예약 주소 범위입니다"})
    if low in SYSTEM:
        findings.append({"code": "SYSTEM_CONTRACT", "level": "caution",
                         "detail": SYSTEM[low] + " 주소입니다. 돈을 받는 사람의 주소가 맞는지 확인하세요"})
    blocked = [b.lower() for b in input.get("blocklist") or [] if _is_address(b)]
    if low in blocked:
        findings.append({"code": "BLOCKLISTED", "level": "danger", "detail": "보내면 안 되는 주소 목록에 있습니다"})
    known = [k.lower() for k in input.get("known") or [] if _is_address(k)]
    if low in known:
        findings.append({"code": "KNOWN", "level": "info", "detail": "아는 주소 목록에 있는 주소입니다"})
    else:
        for k in known:
            if k[2:6] == low[2:6] and k[-4:] == low[-4:]:
                findings.append({"code": "LOOKALIKE", "level": "danger",
                                 "detail": "아는 주소 " + to_checksum(k) + " 와 앞뒤 4자리만 같습니다. 주소 바꿔치기가 의심됩니다"})
    levels = {f["level"] for f in findings}
    verdict = "danger" if "danger" in levels else "caution" if "caution" in levels else "ok"
    return {"verdict": verdict, "checksum": checksum, "findings": findings}
