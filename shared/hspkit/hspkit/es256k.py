"""ES256K (ECDSA secp256k1 + SHA-256) JWT for HSP ``merchant_authorization``.

Header ``{"alg":"ES256K","typ":"JWT"}``; claims iss, sub, aud="HashkeyMerchant",
iat, exp, jti, cart_hash. Signatures are raw 64-byte r||s (JOSE), low-S normalised.
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
AUDIENCE = "HashkeyMerchant"


class JwtError(ValueError):
    pass


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def generate_keypair() -> tuple[str, str]:
    """Return (private_pem PKCS8, public_pem SPKI) on secp256k1."""
    key = ec.generate_private_key(ec.SECP256K1())
    priv = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return priv, pub


def public_pem_from_private(private_pem: str) -> str:
    key = _load_private(private_pem)
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()


def _load_private(private_pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(private_pem.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256k1":
        raise JwtError("merchant key must be a secp256k1 EC private key")
    return key


def _load_public(public_pem: str) -> ec.EllipticCurvePublicKey:
    key = serialization.load_pem_public_key(public_pem.encode())
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256k1":
        raise JwtError("public key must be secp256k1")
    return key


def sign_jwt(claims: dict[str, Any], private_pem: str) -> str:
    header = {"alg": "ES256K", "typ": "JWT"}
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
    )
    der = _load_private(private_pem).sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    if s > SECP256K1_N // 2:
        s = SECP256K1_N - s
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{b64url(sig)}"


def decode_unverified(token: str) -> tuple[dict, dict]:
    try:
        h, p, _ = token.split(".")
        return json.loads(b64url_decode(h)), json.loads(b64url_decode(p))
    except Exception as e:  # noqa: BLE001
        raise JwtError("malformed JWT") from e


def verify_jwt(token: str, public_pem: str, *, audience: str = AUDIENCE, leeway: int = 60,
               now: int | None = None) -> dict:
    """Verify signature, alg, aud and time claims. Returns claims."""
    try:
        h_b64, p_b64, s_b64 = token.split(".")
    except ValueError as e:
        raise JwtError("malformed JWT") from e
    header = json.loads(b64url_decode(h_b64))
    if header.get("alg") != "ES256K":
        raise JwtError("alg must be ES256K")
    sig = b64url_decode(s_b64)
    if len(sig) != 64:
        raise JwtError("bad signature length")
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    try:
        _load_public(public_pem).verify(
            utils.encode_dss_signature(r, s), f"{h_b64}.{p_b64}".encode(), ec.ECDSA(hashes.SHA256())
        )
    except InvalidSignature as e:
        raise JwtError("signature verification failed") from e
    claims = json.loads(b64url_decode(p_b64))
    t = int(now if now is not None else time.time())
    if claims.get("aud") != audience:
        raise JwtError("aud mismatch")
    if "exp" in claims and t > int(claims["exp"]) + leeway:
        raise JwtError("JWT expired")
    if "iat" in claims and int(claims["iat"]) > t + leeway:
        raise JwtError("iat in the future")
    return claims


def merchant_claims(merchant_name: str, cart_hash: str, ttl_seconds: int = 3600) -> dict[str, Any]:
    iat = int(time.time())
    return {
        "iss": merchant_name,
        "sub": merchant_name,
        "aud": AUDIENCE,
        "iat": iat,
        "exp": iat + ttl_seconds,
        "jti": f"JWT-{iat}-{secrets.token_hex(6)}",
        "cart_hash": cart_hash,
    }
