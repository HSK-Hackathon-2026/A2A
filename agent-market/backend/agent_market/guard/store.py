"""Spend Guard database schema (``DATA_DIR/guard/guard.db``) and the column additions older files need."""
from __future__ import annotations

from hspkit.db import Database

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  name TEXT PRIMARY KEY,
  api_key TEXT NOT NULL UNIQUE,
  is_admin INTEGER DEFAULT 0,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS wallets (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  label TEXT NOT NULL,
  kind TEXT NOT NULL,
  owner TEXT,
  address TEXT NOT NULL UNIQUE,
  enc_key TEXT NOT NULL,
  frozen INTEGER DEFAULT 0,
  policy TEXT NOT NULL,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_wallets_project ON wallets(project);
CREATE TABLE IF NOT EXISTS budgets (
  scope_id TEXT PRIMARY KEY,
  wallet_id TEXT NOT NULL,
  project TEXT NOT NULL,
  label TEXT,
  limit_usd TEXT NOT NULL,
  expires_at TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  wallet_id TEXT NOT NULL,
  wallet_label TEXT,
  payer TEXT,
  agent TEXT,
  scope_id TEXT,
  purpose TEXT,
  kind TEXT NOT NULL,
  flow_id TEXT,
  merchant_name TEXT,
  cart_mandate_id TEXT,
  payment_request_id TEXT,
  pay_to TEXT,
  amount_usd TEXT,
  token TEXT,
  network TEXT,
  method_index INTEGER,
  result TEXT NOT NULL,
  checks TEXT,
  violations TEXT,
  summary TEXT,
  context TEXT,
  items TEXT,
  mandate_hash TEXT,
  signature TEXT,
  execution_status TEXT,
  payment TEXT,
  tx_hash TEXT,
  error TEXT,
  approval_id TEXT,
  created_at TEXT,
  updated_at TEXT,
  expected TEXT,
  cart_expiry TEXT,
  signed_until INTEGER,
  pay_outcome TEXT,
  wait_for TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_wallet ON decisions(wallet_id, created_at);
CREATE INDEX IF NOT EXISTS idx_decisions_project ON decisions(project, created_at);
CREATE INDEX IF NOT EXISTS idx_decisions_cart ON decisions(wallet_id, cart_mandate_id);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  decision_id TEXT NOT NULL,
  project TEXT NOT NULL,
  wallet_id TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  decided_by TEXT,
  created_at TEXT,
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS spend (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_id TEXT NOT NULL,
  decision_id TEXT NOT NULL UNIQUE,
  scope_id TEXT,
  amount_usd TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_spend_wallet ON spend(wallet_id, created_at);
CREATE INDEX IF NOT EXISTS idx_spend_scope ON spend(scope_id);
CREATE TABLE IF NOT EXISTS merchants (
  name TEXT PRIMARY KEY,
  public_key_pem TEXT,
  pay_to TEXT,
  app_key TEXT,
  source TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS refunds (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  flow_id TEXT NOT NULL,
  decision_id TEXT NOT NULL,
  amount_usd TEXT NOT NULL,
  created_at TEXT
);
-- one row per signature a guarded wallet made for an HSP order (the "one live signature per wallet" rule)
CREATE TABLE IF NOT EXISTS signatures (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_id TEXT NOT NULL,
  payer TEXT NOT NULL,
  flow_id TEXT NOT NULL,
  decision_id TEXT,
  nonce TEXT,
  token TEXT,
  chain_id INTEGER,
  protocol TEXT,
  amount_token TEXT,
  signing_until INTEGER,
  signed_until INTEGER,
  outcome TEXT,
  attribution_verified INTEGER,
  authorization_seen TEXT,
  authorization_checked_at TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_signatures_payer ON signatures(payer, created_at);
CREATE INDEX IF NOT EXISTS idx_signatures_decision ON signatures(decision_id);
"""

# columns added after the first release: (table, column, type)
_ADDED = [("decisions", "expected", "TEXT"), ("decisions", "cart_expiry", "TEXT"),
          ("decisions", "signed_until", "INTEGER"), ("decisions", "pay_outcome", "TEXT"),
          ("decisions", "wait_for", "TEXT")]


def open_db(path: str) -> Database:
    """The guard database with every column this version uses (older files gain the missing ones)."""
    db = Database(path)
    for table, column, kind in _ADDED:  # before the schema: its indexes may name the new columns
        cols = {r["name"] for r in db.query(f"PRAGMA table_info({table})")}
        if cols and column not in cols:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    return db
