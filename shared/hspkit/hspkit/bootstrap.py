"""Service bootstrap helper: custodied wallets kept under a stable key.

A service asks the Spend Guard for a wallet by a key of its own (``treasury:market``, ``user:<id>``,
``provider:<id>``). The guard's wallet id is remembered in ``<data_dir>/guard-wallets.json``, so the same key gives
the same wallet after a restart. Wallets start empty: on a public testnet they are funded from a faucet by a person.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .guard_client import GuardClient, GuardError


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


async def ensure_wallet(guard: GuardClient, data_dir: Path, key: str, label: str, kind: str = "agent", *,
                        policy: dict | None = None, owner: str | None = None) -> dict[str, Any]:
    """The guard wallet stored under ``key``; created (with ``policy``) the first time. A known wallet is found
    in the guard's wallet list, which reads no balance: start-up must not wait on the payment chain's node."""
    path = data_dir / "guard-wallets.json"
    saved = _read(path)
    wid = saved.get(key)
    if wid:
        found = next((w for w in await guard.list_wallets(kind) if w.get("id") == wid), None)
        if found:
            return found
        try:  # stored under another kind: the single-wallet view (it reads the balance)
            return await guard.get_wallet(wid)
        except GuardError as e:
            if e.status != 404:
                raise
    w = await guard.create_wallet(label, kind, policy=policy, owner=owner)
    saved[key] = w["id"]
    _write(path, saved)
    return w
