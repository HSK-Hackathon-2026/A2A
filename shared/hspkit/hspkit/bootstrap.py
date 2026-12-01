"""Service bootstrap helpers: custodied wallets (via the Spend Guard client) and HSP merchant creds.

Sandbox mode registers merchants with the local HSP gateway sandbox (mirrors the
HashKey merchant onboarding: upload ES256K public key → receive app_key/app_secret).
Live mode reads credentials from the environment and never auto-registers.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from . import es256k
from .guard_client import GuardClient, GuardError
from .merchant import MerchantConfig
from .networks import parse_method_list

log = logging.getLogger("hspkit.bootstrap")


def _read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "merchant"


async def ensure_wallet(guard: GuardClient, data_dir: Path, key: str, label: str, kind: str = "agent", *,
                        policy: dict | None = None, fund: dict[str, str] | None = None,
                        owner: str | None = None) -> dict[str, Any]:
    path = data_dir / "guard-wallets.json"
    saved = _read(path)
    wid = saved.get(key)
    if wid:
        try:
            return await guard.get_wallet(wid)
        except GuardError as e:
            if e.status != 404:
                raise
    w = await guard.create_wallet(label, kind, policy=policy, fund=fund, owner=owner)
    saved[key] = w["id"]
    _write(path, saved)
    return w


async def ensure_merchant(*, gateway_url: str, data_dir: Path, name: str, webhook_url: str | None,
                          pay_to: str, methods: str = "hashkey-testnet:USDC,hashkey-testnet:USDT",
                          mode: str = "sandbox", env_prefix: str = "HSP",
                          previous_names: Sequence[str] = ()) -> MerchantConfig:
    """Sandbox: reuse (or register) the merchant at the gateway. ``previous_names``: names this merchant was registered
    under before — their saved credentials are reused and the gateway record is renamed in place (same app_key, so
    earlier flows stay queryable); a gateway that cannot rename gets a fresh registration under ``name``."""
    toks = parse_method_list(methods)
    if mode == "live":
        def env(k: str) -> str:
            v = os.environ.get(f"{env_prefix}_{k}")
            if not v:
                raise RuntimeError(f"live mode requires {env_prefix}_{k}")
            return v
        key_path = env("MERCHANT_PRIVATE_KEY_PATH")
        # HSP pays the merchant's treasury by default: the guard holds its key, so refunds and settlements can go out
        return MerchantConfig(base_url=gateway_url, app_key=env("APP_KEY"), app_secret=env("APP_SECRET"),
                              merchant_name=os.environ.get(f"{env_prefix}_MERCHANT_NAME", name),
                              private_key_pem=Path(key_path).read_text(),  # noqa: ASYNC240
                              pay_to=os.environ.get(f"{env_prefix}_PAY_TO") or pay_to, methods=toks)

    path = data_dir / f"hsp-merchant-{slugify(name)}.json"
    saved = _read(path)
    legacy: Path | None = None
    if not saved.get("app_key"):
        for old in previous_names:
            old_path = data_dir / f"hsp-merchant-{slugify(old)}.json"
            if old != name and old_path != path and _read(old_path).get("app_key"):
                saved, legacy = _read(old_path), old_path
                break
    base = gateway_url.rstrip("/")
    async with httpx.AsyncClient(timeout=10) as c:
        if saved.get("app_key") and saved.get("gateway_url") == base and saved.get("pay_to") == pay_to:
            r = await c.get(f"{base}/sandbox/merchants/{saved['app_key']}")
            if r.status_code == 200:
                cur = r.json()
                patch: dict[str, Any] = {}
                if cur.get("webhook_url") != webhook_url:
                    patch["webhook_url"] = webhook_url
                if cur.get("merchant_name") != name:
                    patch["merchant_name"] = name
                renamed = True
                if patch:
                    p = await c.put(f"{base}/sandbox/merchants/{saved['app_key']}", json=patch)
                    if "merchant_name" in patch:
                        renamed = p.status_code < 300 and (p.json() or {}).get("merchant_name") == name
                        if renamed:
                            log.info("renamed sandbox merchant %s → %s (%s)", cur.get("merchant_name"), name,
                                     saved["app_key"])
                        else:
                            log.warning("could not rename sandbox merchant %s → %s: HTTP %s — registering anew",
                                        cur.get("merchant_name"), name, p.status_code)
                if renamed:
                    if saved.get("merchant_name") != name or legacy:
                        saved = {**saved, "merchant_name": name}
                        _write(path, saved)
                        if legacy:
                            legacy.unlink(missing_ok=True)
                    return MerchantConfig(base_url=base, app_key=saved["app_key"], app_secret=saved["app_secret"],
                                          merchant_name=name, private_key_pem=saved["private_key_pem"],
                                          pay_to=saved["pay_to"], methods=toks)
        priv, pub = es256k.generate_keypair()
        r = await c.post(f"{base}/sandbox/merchants", json={
            "merchant_name": name, "public_key_pem": pub, "webhook_url": webhook_url, "pay_to": [pay_to],
            "replace": True,  # sandbox: our local creds were lost/reset → rotate instead of failing
        })
        if r.status_code >= 400:
            raise RuntimeError(f"sandbox merchant registration failed: {r.status_code} {r.text}")
        d = r.json()["data"]
    saved = {"gateway_url": base, "app_key": d["app_key"], "app_secret": d["app_secret"], "merchant_name": name,
             "private_key_pem": priv, "pay_to": pay_to}
    _write(path, saved)
    if legacy:
        legacy.unlink(missing_ok=True)
    log.info("registered sandbox merchant %s (%s)", name, d["app_key"])
    return MerchantConfig(base_url=base, app_key=d["app_key"], app_secret=d["app_secret"], merchant_name=name,
                          private_key_pem=priv, pay_to=pay_to, methods=toks)
