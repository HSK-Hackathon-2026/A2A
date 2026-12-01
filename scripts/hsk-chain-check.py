#!/usr/bin/env python3
"""HashKey Chain testnet readiness check for the gateway's on-chain mode (CHAIN_MODE=hashkey-testnet).

    .venv/bin/python scripts/hsk-chain-check.py              # chain, USDC contract, relayer, live signature check
    .venv/bin/python scripts/hsk-chain-check.py --gateway http://localhost:4000   # also show the running gateway

Read-only: it uses eth_call and balance queries only, so it never sends a transaction or spends funds.
It creates the relayer key file on first run, so you know which address to fund. It prints the address only,
never the key. Exit code 0 means our signatures are valid on the real USDC contract, and the relayer is ready
if it has gas.
"""
from __future__ import annotations

import argparse
import os
import sys

import httpx
from eth_account import Account
from hsp_gateway.onchain import (
    CHAINS,
    SEL_NAME,
    SEL_VERSION,
    ChainClient,
    ChainConfig,
    ChainError,
    load_relayer_key,
    relayer_key_file,
    signature_selfcheck,
)
from hspkit.canonical import fmt_amount, from_units
from hspkit.networks import TOKENS, find_token

OK, BAD, WARN = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m!\033[0m"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--network", default="hashkey-testnet", choices=sorted(CHAINS))
    ap.add_argument("--rpc", default=None, help="JSON-RPC URL (default: the network's public RPC or HSK_RPC_URL)")
    ap.add_argument("--gateway", default=None, help="running gateway URL to show its chain mode (optional)")
    args = ap.parse_args()
    spec = CHAINS[args.network]
    cfg = ChainConfig.for_network(args.network, rpc_url=args.rpc or os.environ.get("HSK_RPC_URL"),
                                  explorer_url=os.environ.get("HSK_EXPLORER_URL"))
    path = relayer_key_file()
    existed = path.exists() or bool(os.environ.get("HSK_RELAYER_KEY"))
    client = ChainClient(cfg, load_relayer_key(path))
    failures = 0

    print(f"\n\033[1m■ {spec['label']} (chain id {cfg.chain_id})\033[0m  RPC {cfg.rpc_url}")
    try:
        cid = client.chain_id()
        head = client.block_number()
    except ChainError as e:
        print(f"  {BAD} RPC unreachable: {e}")
        return 1
    safe, final = client.tag_number("safe"), client.tag_number("finalized")
    print(f"  {OK if cid == cfg.chain_id else BAD} eth_chainId = {cid}")
    print(f"  {OK} head #{head:,} · safe #{safe:,} (−{head - safe:,}) · finalized #{final:,} (−{head - final:,})"
          if safe is not None and final is not None else f"  {WARN} head #{head:,} · safe/finalized tags unsupported")
    failures += cid != cfg.chain_id

    usdc = find_token(args.network, "USDC")
    assert usdc
    print(f"\n\033[1m■ USDC {usdc.contract}\033[0m  (EIP-3009 · domain \"{usdc.eip712_name}\" v{usdc.eip712_version})")
    print(f"  · name() = {client.read_string(usdc.contract, SEL_NAME)!r} · version() = "
          f"{client.read_string(usdc.contract, SEL_VERSION)!r}")
    try:
        r = signature_selfcheck(client, usdc.to_dict())
    except ChainError as e:
        print(f"  {BAD} self-check failed: {e}")
        return 1
    print(f"  {OK if r['domain_matches'] else BAD} DOMAIN_SEPARATOR on-chain = ours ({r['domain_separator'][:18]}…)")
    print(f"  {OK if r['signature_accepted'] else BAD} our EIP-712 signature passes the contract's check "
          f"→ stops at: {r['genuine_reason']!r}")
    print(f"  {OK if r['tampered_rejected'] else BAD} tampered amount is rejected → {r['tampered_reason']!r}")
    failures += not (r["domain_matches"] and r["signature_accepted"] and r["tampered_rejected"])

    print(f"\n\033[1m■ Gateway relayer (facilitator)\033[0m  key file {path}"
          + ("" if existed else "  \033[33m(new — created now)\033[0m"))
    addr = Account.from_key(load_relayer_key(path)).address
    hsk = client.native_balance(addr)
    print(f"  · address {addr}")
    print(f"  · explorer {client.address_url(addr)}")
    print(f"  {OK if hsk >= 10**15 else WARN} gas: {hsk / 1e18:.6f} {spec['native']}"
          + ("" if hsk >= 10**15 else f" — get testnet {spec['native']} at {spec['faucet_url']}"))
    for tok in TOKENS:
        if tok.network == args.network:
            bal = client.erc20_balance(tok.contract, addr)
            note = "" if bal else " — optional: test funds for the on-chain faucet (new wallets get CHAIN_FAUCET_AMOUNT)"
            print(f"  · {tok.coin}: {fmt_amount(from_units(bal, tok.decimals))}{note}")

    if args.gateway:
        try:
            info = httpx.get(f"{args.gateway.rstrip('/')}/sandbox/info", timeout=10).json().get("chain") or {}
            print(f"\n\033[1m■ Running gateway {args.gateway}\033[0m  mode = {info.get('mode')}"
                  + (f" · relayer {info.get('relayer')}" if info.get("onchain") else
                     "  (simulated — start it with CHAIN_MODE=hashkey-testnet)"))
        except httpx.HTTPError as e:
            print(f"\n  {WARN} gateway not reachable: {e}")

    print("\nNext steps:")
    print(f"  1. Get testnet {spec['native']} (gas) for the relayer address above: {spec['faucet_url']}")
    print("  2. Get test USDC for payments from HSP/HashKey and send it to the user wallet (or to the relayer, for the on-chain faucet).")
    print("  3. Start the gateway with CHAIN_MODE=hashkey-testnet (in .env or as an environment variable).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
