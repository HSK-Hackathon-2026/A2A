#!/usr/bin/env bash
# Delete the local data of AgentPort · Delego (market DB, the Spend Guard's wallets, policies and decisions) for a
# fresh start. The guard's wallets are real testnet wallets: deleting the data deletes their keys. So this script
# first lists every wallet with its on-chain balance and refuses to go on while one of them still holds tokens,
# unless --force is given. Key files in .secrets/ are never touched. Stop the service first (scripts/stop-all.sh).
#   bash scripts/reset-data.sh            list, ask, delete (refuses when a wallet holds tokens)
#   bash scripts/reset-data.sh --yes      no question
#   bash scripts/reset-data.sh --force    delete even though wallets hold tokens (they are lost)
set -euo pipefail
. "$(dirname "$0")/_env.sh"
DATA="${DATA_DIR:-$ROOT/agent-market/data}"
yes=0; force=0
for a in "$@"; do case "$a" in --yes|-y) yes=1;; --force) force=1;; *) echo "unknown option: $a"; exit 2;; esac; done
[ -d "$DATA" ] || { echo "Nothing to delete: $DATA does not exist"; exit 0; }
if lsof -iTCP:"${PORT:-4100}" -sTCP:LISTEN >/dev/null 2>&1; then echo "The service is still running on :${PORT:-4100} — stop it first (bash scripts/stop-all.sh)"; exit 1; fi
held=0
"$PY" - "$DATA" <<'PY' || held=$?
import asyncio, sqlite3, sys
from decimal import Decimal
from pathlib import Path

from hspkit.rail import RailConfig

db = Path(sys.argv[1]) / "guard" / "guard.db"
if not db.exists():
    print("  (no guard wallets)")
    raise SystemExit(0)
rows = sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute("SELECT address, kind, label FROM wallets ORDER BY created_at").fetchall()
rail = RailConfig.from_env()
view = rail.chain_view()

async def main() -> int:
    held = 0
    for address, kind, label in rows:
        raw = await view.balance(rail.token.contract, address) if view else None
        amount = "unknown (node not reachable)" if raw is None else f"{Decimal(raw) / Decimal(10) ** rail.token.decimals} {rail.token.coin}"
        held += 1 if raw is None or raw > 0 else 0
        print(f"  {address}  {kind:<9} {label:<28} {amount}")
    return held

held = asyncio.run(main())
raise SystemExit(3 if held else 0)
PY
echo "This permanently deletes $DATA, including the keys of the wallets listed above (cannot be undone)."
if [ "$held" != 0 ] && [ "$force" != 1 ]; then
  echo "Refusing: at least one wallet holds tokens or could not be checked. Move the tokens out first, or use --force."
  exit 1
fi
if [ "$yes" != 1 ] && [ "$force" != 1 ]; then read -r -p "Continue? [y/N] " a; [ "$a" = "y" ] || { echo "Cancelled"; exit 1; }; fi
rm -rf "$DATA"
echo "✔ Reset done — start again with bash scripts/dev-all.sh and fresh seed data is created. (.secrets/ is untouched)"
