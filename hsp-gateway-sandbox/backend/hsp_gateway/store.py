"""SQLite schema for the gateway sandbox."""
from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS merchants (
  app_key TEXT PRIMARY KEY,
  app_secret TEXT NOT NULL,
  merchant_name TEXT NOT NULL UNIQUE,
  public_key_pem TEXT NOT NULL,
  webhook_url TEXT,
  pay_to TEXT,
  enabled INTEGER DEFAULT 1,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS nonces (
  app_key TEXT NOT NULL,
  nonce TEXT NOT NULL,
  ts INTEGER NOT NULL,
  PRIMARY KEY (app_key, nonce)
);
CREATE TABLE IF NOT EXISTS flows (
  flow_id TEXT PRIMARY KEY,
  app_key TEXT NOT NULL,
  merchant_name TEXT,
  kind TEXT NOT NULL,
  cart_mandate_id TEXT NOT NULL,
  payment_request_id TEXT NOT NULL,
  contents TEXT NOT NULL,
  merchant_authorization TEXT NOT NULL,
  jwt_claims TEXT,
  cart_hash TEXT NOT NULL,
  cart_expiry TEXT NOT NULL,
  redirect_url TEXT,
  options TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT,
  updated_at TEXT,
  UNIQUE (app_key, cart_mandate_id)
);
CREATE INDEX IF NOT EXISTS idx_flows_prid ON flows(app_key, payment_request_id);
CREATE TABLE IF NOT EXISTS payments (
  payment_id TEXT PRIMARY KEY,
  flow_id TEXT NOT NULL,
  app_key TEXT NOT NULL,
  cart_mandate_id TEXT NOT NULL,
  payment_request_id TEXT NOT NULL,
  request_id TEXT NOT NULL UNIQUE,
  payer_address TEXT,
  to_pay_address TEXT,
  token TEXT,
  token_address TEXT,
  network TEXT,
  chain_id INTEGER,
  protocol TEXT,
  product_amount TEXT,
  additional_amount TEXT,
  order_amount TEXT,
  pay_amount TEXT,
  value_units TEXT,
  status TEXT NOT NULL,
  status_reason TEXT,
  tx_hash TEXT,
  block_number INTEGER,
  history TEXT,
  mandate TEXT,
  simulate TEXT,
  deadline_time TEXT,
  created_at TEXT,
  updated_at TEXT,
  broadcast_at TEXT,
  included_at TEXT,
  completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_payments_flow ON payments(flow_id);
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
CREATE TABLE IF NOT EXISTS chain_blocks (
  number INTEGER PRIMARY KEY,
  hash TEXT NOT NULL,
  parent_hash TEXT,
  timestamp TEXT NOT NULL,
  tx_count INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chain_txs (
  hash TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  network TEXT,
  chain_id INTEGER,
  token_address TEXT,
  coin TEXT,
  from_addr TEXT,
  to_addr TEXT,
  value_units TEXT NOT NULL,
  status TEXT NOT NULL,
  fail_reason TEXT,
  block_number INTEGER,
  memo TEXT,
  ref TEXT,
  simulate TEXT,
  created_at TEXT,
  included_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_txs_status ON chain_txs(status);
CREATE INDEX IF NOT EXISTS idx_txs_from ON chain_txs(from_addr);
CREATE INDEX IF NOT EXISTS idx_txs_to ON chain_txs(to_addr);
CREATE TABLE IF NOT EXISTS balances (
  address TEXT NOT NULL,
  token_address TEXT NOT NULL,
  units TEXT NOT NULL,
  PRIMARY KEY (address, token_address)
);
CREATE TABLE IF NOT EXISTS used_nonces (
  token_address TEXT NOT NULL,
  authorizer TEXT NOT NULL,
  nonce TEXT NOT NULL,
  created_at TEXT,
  PRIMARY KEY (token_address, authorizer, nonce)
);
CREATE TABLE IF NOT EXISTS webhooks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  app_key TEXT NOT NULL,
  url TEXT,
  event_key TEXT UNIQUE,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER DEFAULT 0,
  next_at REAL,
  last_error TEXT,
  last_status_code INTEGER,
  created_at TEXT,
  delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_webhooks_status ON webhooks(status, next_at);
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT
);
"""
