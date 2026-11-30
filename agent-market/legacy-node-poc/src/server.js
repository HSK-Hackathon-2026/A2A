'use strict';
// Agent Market — pay-per-call AI agent marketplace on HSP (HashKey Merchant).
const path = require('path');
const crypto = require('crypto');
const express = require('express');
const { JsonStore } = require('./store');
const { setupHsp } = require('./hsp/setup');
const { meetsConfirmation, TERMINAL } = require('./hsp/client');
const { hashCanonical, toMicros, fromMicros } = require('./hsp/canonical');
const { BUILTIN_AGENTS } = require('./agents/builtin');

const PORT = Number(process.env.PORT || 4100);
const DATA_DIR = path.resolve(process.env.DATA_DIR || path.join(__dirname, '..', 'data'));
const ORDER_TTL_SEC = 30 * 60;

const app = express();
const store = new JsonStore(path.join(DATA_DIR, 'db.json'), { agents: [], invocations: [], events: [], webhookSeen: {} });
const handlers = Object.fromEntries(BUILTIN_AGENTS.map((a) => [a.id, a.handler]));

// Seed / refresh built-in agents (drop built-ins that no longer exist)
store.data.agents = store.data.agents.filter((x) => x.kind !== 'builtin' || handlers[x.id]);
for (const a of BUILTIN_AGENTS) {
  const { handler, ...meta } = a; // eslint-disable-line no-unused-vars
  const existing = store.data.agents.find((x) => x.id === a.id);
  if (existing) Object.assign(existing, meta, { kind: 'builtin' });
  else store.data.agents.push({ ...meta, kind: 'builtin', created_at: new Date().toISOString() });
}
store.save();

const { client: hsp, info: hspInfo, publicBaseUrl } = setupHsp({
  app, dataDir: DATA_DIR, port: PORT, merchantName: 'Agent Market',
  log: (type, d) => { if (!(type === 'hsp.request' && d.method === 'GET' && d.code === 0)) store.event(type, d); },
});

// ---------------- helpers ----------------
const now = () => new Date().toISOString();
const newId = (p) => `${p}_${Date.now().toString(36)}${crypto.randomBytes(3).toString('hex')}`;

function confirmationFor(totalUsd) {
  if (process.env.CONFIRMATION_LEVEL) return process.env.CONFIRMATION_LEVEL;
  const m = toMicros(totalUsd);
  if (m < toMicros('1')) return 'payment-included';
  if (m < toMicros('100')) return 'payment-safe';
  return 'payment-finalized';
}

function feeFor(agent) {
  const price = toMicros(agent.price_usd);
  return (price * BigInt(Math.round((agent.fee_rate ?? 0.1) * 10000))) / 10000n;
}

function publicInvocation(inv) {
  const { input, ...rest } = inv;
  return { ...rest, input_preview: JSON.stringify(input).slice(0, 160) };
}

function paymentRequired(inv, reason = 'payment_required') {
  return {
    error: reason,
    invocation_id: inv.id,
    status: inv.status,
    payment: {
      protocol: 'hsp',
      payment_url: inv.hsp.payment_url,
      cart_mandate_id: inv.hsp.cart_mandate_id,
      payment_request_id: inv.hsp.payment_request_id,
      hsp_status: inv.hsp.status,
      amount: inv.total_usd,
      breakdown: { price: inv.price_usd, platform_fee: inv.fee_usd },
      currency: 'USD',
      accepts: hspInfo.methods,
      pay_to: hspInfo.payTo,
      confirmation_required: inv.confirmation_level,
      expires_at: inv.expires_at,
    },
    retry: { header: 'X-HSP-Payment', value: inv.id },
  };
}

function applyPayment(inv, p, source) {
  if (!p) return;
  if (p.content_id && p.content_id !== inv.hsp.cart_mandate_id) {
    store.event('hsp.mismatch', { invocation: inv.id, reason: 'cart_mandate_id mismatch', source });
    return;
  }
  const prev = inv.hsp.status;
  Object.assign(inv.hsp, {
    status: p.status,
    status_reason: p.status_reason || null,
    request_id: p.request_id || inv.hsp.request_id || null,
    tx_signature: p.tx_signature || inv.hsp.tx_signature || null,
    payer_address: p.payer_address || inv.hsp.payer_address || null,
    token: p.token || inv.hsp.token || null,
    network: p.network || inv.hsp.network || null,
    pay_amount: p.pay_amount || inv.hsp.pay_amount || null,
    updated_at: now(),
  });
  if (prev !== p.status) store.event('hsp.status', { invocation: inv.id, from: prev, to: p.status, source });

  if (['payment_required', 'payment_pending'].includes(inv.status)) {
    if (p.status === 'payment-failed') {
      inv.status = 'payment_failed';
    } else if (meetsConfirmation(p.status, inv.confirmation_level)) {
      // business validation: amount paid must cover the invocation total
      const paid = p.order_amount || p.pay_amount;
      if (paid && toMicros(paid) < toMicros(inv.total_usd)) {
        inv.status = 'payment_mismatch';
        store.event('hsp.mismatch', { invocation: inv.id, reason: `paid ${paid} < due ${inv.total_usd}`, source });
      } else {
        inv.status = 'paid';
        inv.paid_at = now();
      }
    } else if (p.status !== 'payment-required') {
      inv.status = 'payment_pending';
    }
  }
  store.save();
}

async function refreshPayment(inv) {
  if (!inv.hsp || TERMINAL.has(inv.hsp.status)) return;
  if (!['payment_required', 'payment_pending'].includes(inv.status)) return;
  if (Date.parse(inv.expires_at) < Date.now() && inv.hsp.status === 'payment-required') {
    inv.status = 'expired';
    store.save();
    return;
  }
  try {
    const p = await hsp.getPayment({ payment_request_id: inv.hsp.payment_request_id });
    applyPayment(inv, p, 'poll');
  } catch (e) {
    if (e.code !== 10003) store.event('hsp.poll.error', { invocation: inv.id, error: e.message });
  }
}

async function runAgent(agent, inv) {
  if (agent.kind === 'builtin') return handlers[agent.id](inv.input || {});
  const r = await fetch(agent.endpoint, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Market-Invocation': inv.id },
    body: JSON.stringify({ input: inv.input, invocation_id: inv.id }),
    signal: AbortSignal.timeout(15000),
  });
  const txt = await r.text();
  if (!r.ok) throw new Error(`provider endpoint HTTP ${r.status}: ${txt.slice(0, 200)}`);
  try { return JSON.parse(txt); } catch { return { text: txt }; }
}

async function execute(agent, inv) {
  inv.status = 'executing';
  store.save();
  const t0 = Date.now();
  try {
    inv.result = await runAgent(agent, inv);
    inv.status = 'completed';
  } catch (e) {
    inv.status = 'execution_failed';
    inv.error = e.message;
  }
  inv.duration_ms = Date.now() - t0;
  inv.completed_at = now();
  agent.calls = (agent.calls || 0) + 1;
  agent.total_ms = (agent.total_ms || 0) + inv.duration_ms;
  store.event('agent.executed', { invocation: inv.id, agent: agent.id, status: inv.status, ms: inv.duration_ms });
  store.save();
}

function receipt(inv) {
  return {
    invocation_id: inv.id,
    agent_id: inv.agent_id,
    amount_usd: inv.total_usd,
    cart_mandate_id: inv.hsp.cart_mandate_id,
    payment_request_id: inv.hsp.payment_request_id,
    flow_id: inv.hsp.flow_id,
    hsp_status: inv.hsp.status,
    tx_signature: inv.hsp.tx_signature,
    payer_address: inv.hsp.payer_address,
    token: inv.hsp.token,
    network: inv.hsp.network,
    input_hash: inv.input_hash,
    paid_at: inv.paid_at,
  };
}

// ---------------- webhook (raw body, before json parser) ----------------
app.post('/webhooks/hsp', express.raw({ type: '*/*', limit: '256kb' }), (req, res) => {
  const raw = req.body.toString('utf8');
  const v = hsp.verifyWebhook(raw, req.get('X-Signature'));
  if (!v.ok) {
    store.event('webhook.rejected', { reason: v.reason });
    return res.status(401).json({ code: 10002, msg: v.reason });
  }
  const evt = JSON.parse(raw);
  const key = `${evt.request_id}:${evt.status}`;
  if (store.data.webhookSeen[key]) return res.json({ code: 0, duplicate: true });
  store.data.webhookSeen[key] = Date.now();
  store.event('webhook.received', { cart_mandate_id: evt.cart_mandate_id, status: evt.status, request_id: evt.request_id });
  const inv = store.data.invocations.find((i) => i.hsp && i.hsp.cart_mandate_id === evt.cart_mandate_id);
  if (inv) applyPayment(inv, { ...evt, content_id: evt.cart_mandate_id }, 'webhook');
  res.json({ code: 0 });
});

app.use(express.json({ limit: '512kb' }));
app.use(express.static(path.join(__dirname, '..', 'public')));

// ---------------- API ----------------
app.get('/api/config', (req, res) => res.json({ hsp: hspInfo, order_ttl_sec: ORDER_TTL_SEC }));

app.get('/api/agents', (req, res) => {
  const q = String(req.query.q || '').toLowerCase();
  const list = store.data.agents.filter((a) => !q || `${a.name} ${a.description} ${a.category} ${a.provider}`.toLowerCase().includes(q));
  res.json(list.map((a) => ({
    ...a,
    total_usd: fromMicros(toMicros(a.price_usd) + feeFor(a)),
    avg_ms: a.calls ? Math.round(a.total_ms / a.calls) : null,
  })));
});

app.get('/api/agents/:id', (req, res) => {
  const a = store.data.agents.find((x) => x.id === req.params.id);
  if (!a) return res.status(404).json({ error: 'agent not found' });
  res.json({ ...a, total_usd: fromMicros(toMicros(a.price_usd) + feeFor(a)) });
});

app.post('/api/agents', (req, res) => {
  const { name, provider, category, description, price_usd, endpoint, sample_input } = req.body || {};
  if (!name || !provider || !endpoint) return res.status(400).json({ error: 'name, provider, endpoint are required' });
  let u;
  try { u = new URL(endpoint); } catch { return res.status(400).json({ error: 'endpoint must be a URL' }); }
  if (!['http:', 'https:'].includes(u.protocol)) return res.status(400).json({ error: 'endpoint must be http(s)' });
  let price;
  try { price = toMicros(price_usd); } catch { return res.status(400).json({ error: 'price_usd must be a decimal' }); }
  if (price < toMicros('0.01') || price > toMicros('100')) return res.status(400).json({ error: 'price_usd must be 0.01 ~ 100' });
  const agent = {
    id: newId('agt'), kind: 'http', name, provider, category: category || '기타',
    description: description || '', price_usd: fromMicros(price), fee_rate: 0.1, endpoint,
    sample_input: sample_input || {}, created_at: now(),
  };
  store.data.agents.push(agent);
  store.event('agent.registered', { agent: agent.id, name, provider });
  res.status(201).json(agent);
});

app.post('/api/agents/:id/invoke', async (req, res) => {
  const agent = store.data.agents.find((x) => x.id === req.params.id);
  if (!agent) return res.status(404).json({ error: 'agent not found' });
  const paymentRef = req.get('X-HSP-Payment');

  // ---- retry with payment reference ----
  if (paymentRef) {
    const inv = store.data.invocations.find((i) => i.id === paymentRef);
    if (!inv || inv.agent_id !== agent.id) return res.status(404).json({ error: 'invocation not found for this agent' });
    if (inv.status === 'completed' || inv.status === 'execution_failed') {
      return res.status(inv.status === 'completed' ? 200 : 502).json({ invocation_id: inv.id, status: inv.status, result: inv.result, error: inv.error, receipt: receipt(inv), cached: true });
    }
    if (inv.status === 'executing') return res.status(409).json({ error: 'executing', invocation_id: inv.id });
    await refreshPayment(inv);
    if (inv.status === 'paid') {
      await execute(agent, inv);
      return res.status(inv.status === 'completed' ? 200 : 502).json({ invocation_id: inv.id, status: inv.status, result: inv.result, error: inv.error, receipt: receipt(inv) });
    }
    res.set('X-Payment-Required', 'hsp');
    const reason = inv.status === 'payment_failed' ? 'payment_failed' : inv.status === 'expired' ? 'payment_expired'
      : inv.status === 'payment_mismatch' ? 'payment_mismatch' : 'payment_pending';
    return res.status(402).json(paymentRequired(inv, reason));
  }

  // ---- first call: freeze input, create HSP order, respond 402 ----
  const input = (req.body && req.body.input) || {};
  if (!Object.keys(input).length) return res.status(400).json({ error: 'body.input is required', sample_input: agent.sample_input });
  const fee = feeFor(agent);
  const price = toMicros(agent.price_usd);
  const id = newId('inv');
  const inv = {
    id,
    agent_id: agent.id,
    agent_name: agent.name,
    provider: agent.provider,
    consumer: req.get('X-Consumer') || 'anonymous',
    input,
    input_hash: hashCanonical(input),
    price_usd: fromMicros(price),
    fee_usd: fromMicros(fee),
    total_usd: fromMicros(price + fee),
    confirmation_level: confirmationFor(fromMicros(price + fee)),
    status: 'payment_required',
    created_at: now(),
    expires_at: new Date(Date.now() + ORDER_TTL_SEC * 1000).toISOString(),
    hsp: { cart_mandate_id: `AM-${id}`, payment_request_id: `AMPR-${id}`, status: null },
  };
  try {
    const contents = hsp.buildCartContents({
      cartId: inv.hsp.cart_mandate_id,
      paymentRequestId: inv.hsp.payment_request_id,
      items: [{ label: `${agent.name} 1회 호출`, amount: inv.price_usd }],
      fees: [{ label: `플랫폼 수수료 (${Math.round((agent.fee_rate ?? 0.1) * 100)}%)`, amount: inv.fee_usd }],
      expiresInSec: ORDER_TTL_SEC,
    });
    const order = await hsp.createOrder({ contents, redirectUrl: `${publicBaseUrl}/paid.html?inv=${id}` });
    inv.hsp.payment_url = order.payment_url;
    inv.hsp.flow_id = order.payment_url.split('/').filter(Boolean).pop();
    inv.hsp.status = 'payment-required';
  } catch (e) {
    store.event('hsp.order.error', { agent: agent.id, error: e.message });
    return res.status(502).json({ error: 'hsp_order_failed', detail: e.message });
  }
  store.data.invocations.unshift(inv);
  store.data.invocations.length = Math.min(store.data.invocations.length, 2000);
  store.event('invocation.created', { invocation: id, agent: agent.id, total: inv.total_usd, consumer: inv.consumer });
  res.set('X-Payment-Required', 'hsp');
  res.status(402).json(paymentRequired(inv));
});

app.get('/api/invocations', (req, res) => {
  const { consumer, agent } = req.query;
  res.json(store.data.invocations
    .filter((i) => (!consumer || i.consumer === consumer) && (!agent || i.agent_id === agent))
    .slice(0, 200).map(publicInvocation));
});

app.get('/api/invocations/:id', async (req, res) => {
  const inv = store.data.invocations.find((i) => i.id === req.params.id);
  if (!inv) return res.status(404).json({ error: 'not found' });
  if (req.query.refresh) await refreshPayment(inv);
  res.json({ ...inv, receipt: receipt(inv) });
});

app.get('/api/ledger', (req, res) => {
  const PAID = new Set(['paid', 'executing', 'completed', 'execution_failed']);
  const byProvider = {};
  const byAgent = {};
  let gross = 0n; let fees = 0n; let count = 0;
  for (const i of store.data.invocations) {
    if (!PAID.has(i.status)) continue;
    const p = toMicros(i.price_usd); const f = toMicros(i.fee_usd);
    gross += p + f; fees += f; count++;
    const bp = byProvider[i.provider] ||= { provider: i.provider, calls: 0, sales: 0n, payable: 0n };
    bp.calls++; bp.sales += p; bp.payable += p;
    const ba = byAgent[i.agent_id] ||= { agent_id: i.agent_id, agent_name: i.agent_name, calls: 0, revenue: 0n, fees: 0n };
    ba.calls++; ba.revenue += p; ba.fees += f;
  }
  const fmt = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, typeof v === 'bigint' ? fromMicros(v) : v]));
  const pending = store.data.invocations.filter((i) => ['payment_required', 'payment_pending'].includes(i.status)).length;
  res.json({
    totals: { paid_calls: count, gross_usd: fromMicros(gross), platform_fees_usd: fromMicros(fees), provider_payable_usd: fromMicros(gross - fees), pending_payments: pending },
    providers: Object.values(byProvider).map(fmt),
    agents: Object.values(byAgent).map(fmt),
  });
});

app.get('/api/events', (req, res) => res.json(store.data.events.slice(0, 200)));

// Example of an external provider-hosted agent (used to demo POST /api/agents registration).
const UNIT = { mm: 0.001, cm: 0.01, m: 1, in: 0.0254, ft: 0.3048, kg: 1, g: 0.001, lb: 0.45359237 };
app.post('/examples/unit-convert', (req, res) => {
  const { value, from, to } = (req.body && req.body.input) || {};
  if (!(from in UNIT) || !(to in UNIT)) return res.status(400).json({ error: `units: ${Object.keys(UNIT).join(', ')}` });
  const mass = ['kg', 'g', 'lb'];
  if (mass.includes(from) !== mass.includes(to)) return res.status(400).json({ error: 'incompatible units' });
  res.json({ value: Number(value), from, to, result: Number(((Number(value) * UNIT[from]) / UNIT[to]).toPrecision(10)) });
});

// Background poller (covers live mode where the webhook URL may not be reachable).
setInterval(async () => {
  const pending = store.data.invocations.filter((i) => ['payment_required', 'payment_pending'].includes(i.status)).slice(0, 30);
  for (const inv of pending) await refreshPayment(inv);
}, Number(process.env.POLL_MS || 3000)).unref();

app.listen(PORT, () => {
  console.log(`Agent Market  → ${publicBaseUrl}`);
  console.log(`HSP mode: ${hspInfo.mode}  base: ${hspInfo.baseUrl}  methods: ${hspInfo.methods.join(', ')}`);
});

process.on('SIGINT', () => { store.flush(); process.exit(0); });
