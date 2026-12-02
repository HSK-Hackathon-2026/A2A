"""Spend Guard built into Delego (it custodies the account wallet for every channel).

Keys are custodied here, every payment is checked against the wallet's spend policy *before* the EIP-712 signature,
over-threshold payments wait for a human, and every decision is kept as an audit log. The agent can read the guard's
state but cannot change policy or approve its own payments — only the human in the UI can.

``EmbeddedGuard`` runs the engine inside the AgentPort · Delego process: the market's own endpoints call ``Guard``
directly, and payment code that speaks the guard protocol (``hspkit.guard_client.GuardClient``) reaches the same
engine through an in-process ASGI transport (no port, no network hop).
"""
from __future__ import annotations

from pathlib import Path

import httpx
from hspkit.guard_client import GuardClient
from hspkit.rail import RailConfig

from .api import build_api
from .rules import CHANNELS, RULES, channel_label, channel_of
from .service import DEFAULT_POLICY, Guard, GuardHttpError

__all__ = ["CHANNELS", "DEFAULT_POLICY", "RULES", "EmbeddedGuard", "Guard", "GuardHttpError", "RailConfig",
           "build_api", "channel_label", "channel_of"]


class EmbeddedGuard:
    BASE_URL = "http://spend-guard.internal"

    def __init__(self, data_dir: str | Path, rail: RailConfig):
        self.guard = Guard(Path(data_dir), rail)
        self.api = build_api(self.guard)
        # raise_app_exceptions=False: an engine error becomes an HTTP 500 → GuardError, exactly like a remote guard
        self.transport = httpx.ASGITransport(app=self.api, raise_app_exceptions=False)

    @property
    def rail(self) -> RailConfig:
        return self.guard.rail

    def client(self, project: str, *, timeout: float = 300.0) -> GuardClient:
        """Guard-protocol client for ``project`` (key issued from the embedded store, never leaves the process)."""
        key = self.guard.bootstrap_project(project)
        return GuardClient(self.BASE_URL, key, timeout=timeout, transport=self.transport)

    def start(self) -> None:
        self.guard.start()

    async def stop(self) -> None:
        await self.guard.stop()
