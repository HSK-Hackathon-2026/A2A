"""A self-custody payer's own payment records: one live signature per wallet, the 24-hour total, payments that may
have moved but are not confirmed.

These are the rules of ``scripts/hsp-mcp-pay.py`` as a library (no ``sys.exit``, no printing). Records are kept in
memory and, when ``directory`` is given, in the same JSON files the script writes (one file per HSP flow, the same
file names and fields), so the CLI and an in-library payer that share a directory see each other's signatures.

Why a signature matters after the payment: an EIP-3009 authorization stays valid until its deadline. A second
order paid while an earlier signature could still be submitted could move money twice, so a wallet signs again
only when every earlier signature is dead, or the chain shows its nonce used (it can never move money again).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..auto_pay import ChainView
from ..hsp_mcp_pay import PayResult
from ..util import now

try:  # the CLI locks the same files; POSIX only
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

CLOCK_MARGIN_SEC = 120


class RecordError(RuntimeError):
    """A record cannot be read or written, or belongs to another wallet: nothing is signed."""


def _deadline(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def record_name(flow_id: str) -> str:
    """The record's file name for a flow. The id comes from the server, so it never decides the directory."""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", flow_id or ""):
        return flow_id
    return "flow-" + hashlib.sha256((flow_id or "").encode()).hexdigest()[:16]


def same_payer(record: dict[str, Any], payer: str) -> bool:
    return not record.get("payer") or not payer or str(record["payer"]).lower() == payer.lower()


def _over(r: dict[str, Any]) -> bool:
    """The payment is over as far as this payer knows: HSP reported it settled under the team name and the run
    that signed came to an orderly end."""
    return r.get("outcome") == "settled" and r.get("attribution_verified") is True and not r.get("signing_until")


def _spent(r: dict[str, Any]) -> bool:
    if r.get("authorization_used") is not True:
        return False
    return r.get("authorization_seen") != "latest" or _over(r)


class PaymentRecords:
    def __init__(self, directory: str | Path | None = None):
        self.directory = Path(directory) if directory else None
        self._mem: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ storage
    def _path(self, flow_id: str) -> Path | None:
        return self.directory / f"{record_name(flow_id)}.json" if self.directory else None

    def read(self, flow_id: str) -> dict[str, Any]:
        path = self._path(flow_id)
        if path is None:
            return dict(self._mem.get(record_name(flow_id)) or {})
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def write(self, flow_id: str, record: dict[str, Any]) -> None:
        """Whole file or nothing: a half-written record would hide a live signature from the next run."""
        self._mem[record_name(flow_id)] = dict(record)
        path = self._path(flow_id)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _all(self) -> Iterator[dict[str, Any]]:
        if self.directory is None:
            yield from (dict(r) for r in self._mem.values())
            return
        if not self.directory.exists():
            return
        for path in sorted(self.directory.glob("*.json")):
            try:
                r = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(r, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                # an unreadable record may be hiding a live signature: stop, do not guess
                raise RecordError(f"Could not read a payment record: {path} ({e})") from e
            yield r

    def lock(self, payer: str) -> Any:
        """The CLI's lock on this wallet's records (held until the returned handle is closed). None without a
        directory. Raises ``RecordError`` when another run holds it."""
        if self.directory is None or fcntl is None:
            return None
        self.directory.mkdir(parents=True, exist_ok=True)
        f = (self.directory / f"{payer.lower()}.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            f.close()
            raise RecordError("Another run is writing this wallet's payment records") from e
        return f

    # ------------------------------------------------------------------ rules
    def note_signing(self, flow_id: str, payer: str, deadline: int, meta: dict[str, Any] | None = None) -> None:
        """Written right before the wallet signs: a run that dies after this still leaves the deadline behind."""
        old = self.read(flow_id)
        if not same_payer(old, payer):
            raise RecordError(f"This order's record belongs to another wallet ({old['payer']}). Nothing is signed")
        meta = meta or {}
        record = {**old, **meta, "flow_id": flow_id, "payer": payer, "signing_until": deadline,
                  "saved_at": now().isoformat()}
        for stale in ("authorization_used", "authorization_checked_at", "authorization_seen"):
            record.pop(stale, None)
        if meta.get("nonce"):
            signed = [x for x in old.get("signatures") or [] if x.get("nonce") != meta["nonce"]]
            record["signatures"] = signed + [{"nonce": meta["nonce"], "amount_token": meta.get("amount_token"),
                                              "at": now().isoformat(), "until": deadline}]
        self.write(flow_id, record)

    def save(self, res: PayResult, payer: str, *, paid_through: bool = True, extra: dict[str, Any] | None = None) -> None:
        """Add this run's result to the flow's record (earlier results stay in ``history``; a written signature
        deadline is never lowered)."""
        flow_id = res.flow_id or ""
        old = self.read(flow_id)
        if not same_payer(old, payer):
            raise RecordError(f"This order's record belongs to another wallet ({old['payer']})")
        new = {k: v for k, v in res.to_dict().items() if v not in (None, [], "")}
        history = list(old.get("history") or [])
        if old.get("outcome"):
            history.append({k: old.get(k) for k in ("saved_at", "outcome", "reason", "status")})
        record = {**old, **new, **(extra or {}), "saved_at": now().isoformat(), "payer": payer or old.get("payer") or "",
                  "history": history}
        record["outcome"], record["reason"] = res.outcome, res.reason
        record["signed_until"] = max(_deadline(old.get("signed_until")), _deadline(res.signed_until)) or None
        if paid_through:
            record.pop("signing_until", None)
        self.write(flow_id, record)

    def live_signature(self, payer: str) -> int | None:
        """Latest deadline of a signature this payer may still have out, over every recorded flow."""
        latest = 0
        for r in self._all():
            if (r.get("payer") or "").lower() not in ("", payer.lower()):
                continue
            if _spent(r):
                continue
            latest = max(latest, _deadline(r.get("signed_until")), _deadline(r.get("signing_until")))
        return latest or None

    def seconds_left(self, payer: str) -> int:
        alive = self.live_signature(payer)
        return max(0, int((alive or 0) + CLOCK_MARGIN_SEC - time.time())) if alive else 0

    async def refresh_spent(self, view: ChainView, payer: str, chain_id: int) -> int:
        """Ask the chain about this wallet's signatures that may still be out; one whose EIP-3009 nonce is used can
        never move money again. Returns how many were newly found spent. No answer changes nothing."""
        if await view.chain_id() != chain_id:
            return 0
        found = 0
        for r in list(self._all()):
            flow_id = str(r.get("flow_id") or "")
            provisional = r.get("authorization_used") is True and r.get("authorization_seen") == "latest"
            if (r.get("payer") or "").lower() != payer.lower() or (r.get("authorization_used") is True and not provisional):
                continue
            if not (flow_id and r.get("nonce") and r.get("token") and r.get("chain_id") == chain_id
                    and r.get("protocol") == "eip3009"):
                continue
            if max(_deadline(r.get("signed_until")), _deadline(r.get("signing_until"))) + CLOCK_MARGIN_SEC <= time.time():
                continue
            final = await view.authorization_used(r["token"], payer, r["nonce"], "finalized")
            if final is True:
                self.write(flow_id, {**r, "authorization_used": True, "authorization_checked_at": now().isoformat(),
                                     "authorization_seen": "finalized"})
                found += not provisional
                continue
            newest = await view.authorization_used(r["token"], payer, r["nonce"], "latest") if _over(r) else False
            if newest is True and not provisional:
                self.write(flow_id, {**r, "authorization_used": True, "authorization_checked_at": now().isoformat(),
                                     "authorization_seen": "latest"})
                found += 1
            elif provisional and newest is False:
                self.write(flow_id, {k: v for k, v in r.items() if k not in (
                    "authorization_used", "authorization_seen", "authorization_checked_at")})
        return found

    def spent_24h(self, payer: str, decimals: int, but_nonce: str = "") -> Decimal:
        """What this wallet signed for in the last 24 hours (a signature counts whether or not it paid)."""
        total, since = Decimal(0), time.time() - 86400
        for r in self._all():
            if (r.get("payer") or "").lower() != payer.lower():
                continue
            if not (_deadline(r.get("signed_until")) or _deadline(r.get("signing_until"))):
                continue
            try:
                signed = r.get("signatures") or [{"nonce": r.get("nonce"), "at": r.get("saved_at"), "amount_token": r.get(
                    "amount_token") or str(Decimal(int(r["token_total_raw"])) / (Decimal(10) ** decimals))}]
                for x in signed:
                    if x.get("nonce") and x["nonce"] == but_nonce:
                        continue
                    if datetime.fromisoformat(str(x["at"])).timestamp() >= since:
                        total += Decimal(str(x["amount_token"]))
            except (ValueError, KeyError, TypeError, ArithmeticError) as e:
                raise RecordError(f"The amount in a payment record cannot be read ({r.get('flow_id')}), so the 24 h "
                                  "limit cannot be worked out") from e
        return total

    def paid_but_open(self, payer: str) -> list[str]:
        """Orders whose signature the chain shows used while the record does not say settled: money that probably
        moved for a result nobody has collected. Paying again would pay twice."""
        return [str(r.get("flow_id")) for r in self._all()
                if (r.get("payer") or "").lower() == payer.lower() and r.get("authorization_used") is True
                and r.get("outcome") != "settled"]

    def unresolved(self, payer: str) -> list[dict[str, Any]]:
        """Records whose payment result this payer has not seen confirmed while it still matters: the chain shows
        the signature used but the record is not ``settled``, or the outcome is pending / unknown and the signature
        is still alive. Asking HSP again (``track_payment``) settles them; nothing else releases the wallet."""
        out = []
        for r in self._all():
            if (r.get("payer") or "").lower() != payer.lower() or not r.get("flow_id"):
                continue
            used_open = r.get("authorization_used") is True and r.get("outcome") != "settled"
            alive = max(_deadline(r.get("signed_until")), _deadline(r.get("signing_until"))) + CLOCK_MARGIN_SEC > time.time()
            if used_open or (r.get("outcome") in ("pending", "unknown") and alive):
                out.append(r)
        return out
