"""Key custody for the embedded Spend Guard: wallet private keys are encrypted at rest (Fernet / AES-128-CBC + HMAC).

The master key comes from ``GUARD_MASTER_KEY`` or ``<DATA_DIR>/guard/master.key`` (0600). Keys are only decrypted
inside the guard, right before a signature the policy allowed. Production deployments should replace this with an
HSM / cloud KMS signer.
"""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


class Custody:
    def __init__(self, data_dir: Path):
        key = os.environ.get("GUARD_MASTER_KEY")
        if not key:
            path = data_dir / "master.key"
            if path.exists():
                key = path.read_text().strip()
            else:
                key = Fernet.generate_key().decode()
                path.write_text(key)
                os.chmod(path, 0o600)
        self._f = Fernet(key.encode())

    def seal(self, private_key_hex: str) -> str:
        return self._f.encrypt(private_key_hex.encode()).decode()

    def unseal(self, token: str) -> str:
        return self._f.decrypt(token.encode()).decode()
