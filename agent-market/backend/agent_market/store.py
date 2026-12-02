"""AgentPort · Delego SQLite schema."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT,
  pw_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  wallet_id TEXT,
  wallet_address TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at TEXT,
  expires_at TEXT,
  csrf TEXT
);
CREATE TABLE IF NOT EXISTS api_tokens (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  label TEXT,
  prefix TEXT,
  created_at TEXT,
  last_used_at TEXT,
  id TEXT,
  scopes TEXT,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS providers (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  owner_user_id TEXT,
  payout_address TEXT NOT NULL,
  description TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  provider_id TEXT NOT NULL,
  owner_user_id TEXT,
  kind TEXT NOT NULL,
  category TEXT,
  tags TEXT,
  summary TEXT,
  description TEXT,
  pricing TEXT NOT NULL,
  fee_rate TEXT NOT NULL DEFAULT '0.10',
  input_schema TEXT,
  sample_input TEXT,
  endpoint TEXT,
  endpoint_secret TEXT,
  code TEXT,
  code_sha256 TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  version INTEGER DEFAULT 1,
  icon TEXT,
  calls INTEGER DEFAULT 0,
  successes INTEGER DEFAULT 0,
  failures INTEGER DEFAULT 0,
  total_ms INTEGER DEFAULT 0,
  revenue_usd TEXT DEFAULT '0',
  featured INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS invocations (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  user_id TEXT,
  consumer TEXT,
  client TEXT,
  input TEXT,
  input_hash TEXT,
  quote TEXT,
  amount TEXT,
  payment_id TEXT UNIQUE,
  flow_id TEXT,
  status TEXT NOT NULL,
  result TEXT,
  error TEXT,
  duration_ms INTEGER,
  receipt TEXT,
  refund TEXT,
  scope_id TEXT,
  created_at TEXT,
  paid_at TEXT,
  completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_inv_user ON invocations(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_inv_agent ON invocations(agent_id, created_at);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  invocation_id TEXT NOT NULL UNIQUE,
  provider_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  gross TEXT NOT NULL,
  fee TEXT NOT NULL,
  net TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'unsettled',
  settlement_id TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS settlements (
  id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  amount TEXT NOT NULL,
  entries INTEGER,
  status TEXT NOT NULL,
  tx_hash TEXT,
  decision_id TEXT,
  error TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS installs (
  user_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  max_price_usd TEXT,
  created_at TEXT,
  PRIMARY KEY (user_id, agent_id)
);
CREATE TABLE IF NOT EXISTS chat_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  title TEXT,
  budget_usd TEXT,
  scope_id TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  run_id TEXT,
  role TEXT NOT NULL,
  content TEXT,
  data TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_msgs ON chat_messages(session_id, id);
-- A2A tasks: service 'agentport' = a task on an AgentPort agent endpoint (x402 payment round trip),
-- service 'delego' = a request an external agent sent to Delego (context = Delego conversation, task = agent run)
CREATE TABLE IF NOT EXISTS a2a_tasks (
  id TEXT PRIMARY KEY,
  context_id TEXT,
  service TEXT NOT NULL,
  agent_id TEXT,
  user_id TEXT,
  session_id TEXT,
  state TEXT NOT NULL,
  input TEXT,
  payment_id TEXT,
  invocation_id TEXT,
  data TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_a2a_ctx ON a2a_tasks(context_id);
CREATE INDEX IF NOT EXISTS idx_a2a_user ON a2a_tasks(service, user_id, created_at);
"""
