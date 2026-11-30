'use strict';
// HSP Sandbox Gateway — a local, spec-faithful stand-in for the HashKey Merchant gateway.
// Implements the same Merchant API surface, validation and signatures, plus a checkout page
// that simulates the wallet's EIP-712 Payment Mandate signing and the on-chain state machine.
// No funds move. Used when HSP_MODE=sandbox so the full flow can be demonstrated without credentials.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const express = require('express');
const { canonicalJSON, sha256Hex, hashCanonical, toMicros, fromMicros } = require('./canonical');
const { hmacHex, safeEqualHex, verifyEs256kJwt } = require('./crypto');
const { findToken } = require('./networks');

const X402_NORM = 'https://www.x402.org';
const norm = (s) => String(s || '').trim().replace(/\/+$/, '');

function createSandboxGateway({ dataDir, apps, publicBaseUrl, speed = 1 }) {
  const stateFile = path.join(dataDir, 'hsp-sandbox-state.json');
  let state = { orders: {}, payments: {}, flows: {}, webhooks: [] };
  try { state = { ...state, ...JSON.parse(fs.readFileSync(stateFile, 'utf8')) }; } catch { /* fresh */ }
  let saveTimer = null;
  const save = () => {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => fs.writeFileSync(stateFile, JSON.stringify(state, null, 1)), 100);
  };
  const appsByKey = Object.fromEntries(apps.map((a) => [a.appKey, a]));
  const nonces = new Map(); // `${appKey}:${nonce}` -> expiry ms

  const router = express.Router();
  router.use(express.json({ limit: '1mb' }));

  const fail = (res, http, code, msg) => res.status(http).json({ code, msg, data: null });
  const ok = (res, data) => res.json({ code: 0, msg: 'success', data });

  // ---------------- HMAC auth for /api/v1/merchant/* ----------------
  function hmacAuth(req, res, next) {
    const appKey = req.get('X-App-Key');
    const sig = req.get('X-Signature');
    const ts = req.get('X-Timestamp');
    const nonce = req.get('X-Nonce');
    if (!appKey || !sig || !ts || !nonce) return fail(res, 401, 10002, 'missing auth headers');
    const appCfg = appsByKey[appKey];
    if (!appCfg) return fail(res, 404, 50002, 'app not found');
    if (Math.abs(Date.now() / 1000 - Number(ts)) > 300) return fail(res, 401, 10002, 'timestamp out of tolerance');
    if (!/^([0-9a-fA-F]{12,32}|[0-9a-fA-F-]{36})$/.test(nonce)) return fail(res, 401, 10002, 'invalid nonce');
    const nk = `${appKey}:${nonce}`;
    const now = Date.now();
    for (const [k, exp] of nonces) if (exp < now) nonces.delete(k);
    if (nonces.has(nk)) return fail(res, 401, 10002, 'nonce replayed');
    const query = req.originalUrl.includes('?') ? req.originalUrl.slice(req.originalUrl.indexOf('?') + 1) : '';
    const hasBody = req.method !== 'GET' && req.body && Object.keys(req.body).length > 0;
    const bodyHash = hasBody ? sha256Hex(canonicalJSON(req.body)) : '';
    const message = [req.method, req.path, query, bodyHash, ts, nonce].join('\n');
    if (!safeEqualHex(hmacHex(appCfg.appSecret, message), sig)) return fail(res, 401, 10002, 'signature mismatch');
    nonces.set(nk, now + 300_000);
    req.hspApp = appCfg;
    next();
  }

  // ---------------- Cart Mandate validation (mirrors cart-mandate.md rules) ----------------
  function validateCart(body, appCfg) {
    const cm = body && body.cart_mandate;
    const c = cm && cm.contents;
    if (!c) return 'cart_mandate.contents required';
    for (const f of ['id', 'payment_request', 'cart_expiry', 'merchant_name']) if (!c[f]) return `contents.${f} required`;
    if (typeof c.user_cart_confirmation_required !== 'boolean') return 'contents.user_cart_confirmation_required required';
    if (Number.isNaN(Date.parse(c.cart_expiry))) return 'cart_expiry must be RFC 3339';
    if (Date.parse(c.cart_expiry) <= Date.now()) return 'cart_expiry is in the past';
    const md = c.payment_request.method_data;
    if (!Array.isArray(md) || !md.length) return 'method_data required';
    for (const [i, m] of md.entries()) {
      if (norm(m.supported_methods) !== X402_NORM) return `method_data[${i}].supported_methods must be x402`;
      const d = m.data || {};
      if (d.x402Version !== 2) return `method_data[${i}].data.x402Version must be 2`;
      for (const f of ['network', 'chain_id', 'contract_address', 'pay_to', 'coin']) if (!d[f]) return `method_data[${i}].data.${f} required`;
      const t = findToken(d.network, d.coin);
      if (!t || t.chain_id !== d.chain_id || t.contract_address.toLowerCase() !== String(d.contract_address).toLowerCase()) {
        return `method_data[${i}] unsupported chain/token`;
      }
    }
    const det = c.payment_request.details;
    if (!det || !det.id) return 'details.id required';
    const usdOk = (a) => a && a.currency === 'USD' && /^\d+(\.\d+)?$/.test(String(a.value));
    if (!det.total || !usdOk(det.total.amount)) return 'details.total must be USD';
    const total = toMicros(det.total.amount.value);
    if (Array.isArray(det.display_items) && det.display_items.length) {
      if (!det.display_items.every((x) => usdOk(x.amount))) return 'display_items currency must be USD';
      const sum = det.display_items.reduce((s, x) => s + toMicros(x.amount.value), 0n);
      if (sum !== total) return 'sum(display_items) must equal details.total';
    }
    const matched = new Set();
    for (const [mi, mod] of (det.modifiers || []).entries()) {
      if (norm(mod.supported_methods) !== X402_NORM) return `modifiers[${mi}].supported_methods must be x402`;
      if (!Array.isArray(mod.additional_display_items) || !mod.additional_display_items.length) return `modifiers[${mi}].additional_display_items must be non-empty`;
      if (!mod.additional_display_items.every((x) => usdOk(x.amount))) return 'additional_display_items currency must be USD';
      const extra = mod.additional_display_items.reduce((s, x) => s + toMicros(x.amount.value), 0n);
      if (mod.total) {
        if (!usdOk(mod.total.amount)) return `modifiers[${mi}].total must be USD`;
        const mt = toMicros(mod.total.amount.value);
        if (mt <= 0n || mt !== total + extra) return `modifiers[${mi}].total must equal details.total + additional items`;
      }
      const idx = mod.data && mod.data.method_data_indexes;
      const targets = idx ? idx : md.map((_, i) => i);
      if (idx && (!idx.length || new Set(idx).size !== idx.length)) return `modifiers[${mi}].method_data_indexes invalid`;
      for (const i of targets) {
        if (!Number.isInteger(i) || i < 0 || i >= md.length) return `modifiers[${mi}] index out of range`;
        if (matched.has(i)) return `method_data[${i}] matched by two modifiers`;
        matched.add(i);
      }
    }
    // merchant_authorization (ES256K JWT)
    try {
      const { payload } = verifyEs256kJwt(cm.merchant_authorization, appCfg.publicKeyPem);
      const now = Date.now() / 1000;
      if (payload.aud !== 'HashkeyMerchant') return 'JWT aud must be HashkeyMerchant';
      if (!payload.exp || payload.exp < now) return 'JWT expired';
      if (payload.cart_hash !== hashCanonical(c)) return 'JWT cart_hash mismatch';
    } catch (e) {
      return { http: 401, code: 10002, msg: `merchant_authorization: ${e.message}` };
    }
    return null;
  }

  function effectiveTotal(contents, methodIndex) {
    const det = contents.payment_request.details;
    for (const mod of det.modifiers || []) {
      const idx = mod.data && mod.data.method_data_indexes;
      const hit = idx ? idx.includes(methodIndex) : true;
      if (hit) {
        const extra = mod.additional_display_items.reduce((s, x) => s + toMicros(x.amount.value), 0n);
        return { total: mod.total ? toMicros(mod.total.amount.value) : toMicros(det.total.amount.value), extra };
      }
    }
    return { total: toMicros(det.total.amount.value), extra: 0n };
  }

  function createOrder(reusable) {
    return (req, res) => {
      const err = validateCart(req.body, req.hspApp);
      if (err) return typeof err === 'string' ? fail(res, 400, 10001, err) : fail(res, err.http, err.code, err.msg);
      const contents = req.body.cart_mandate.contents;
      const prId = contents.payment_request.details.id;
      if (state.orders[contents.id]) return fail(res, 400, 40001, 'cart_mandate_id already used');
      if (Object.values(state.orders).some((o) => o.payment_request_id === prId)) return fail(res, 409, 10004, 'duplicate payment_request_id');
      const flowId = crypto.randomUUID();
      const order = {
        cart_mandate_id: contents.id,
        payment_request_id: prId,
        flow_id: flowId,
        app_key: req.hspApp.appKey,
        reusable,
        contents,
        redirect_url: req.body.redirect_url || null,
        created_at: new Date().toISOString(),
      };
      state.orders[contents.id] = order;
      state.flows[flowId] = contents.id;
      if (!reusable) state.payments[prId] = newPayment(order, prId, null);
      save();
      ok(res, { payment_request_id: prId, payment_url: `${publicBaseUrl}/flow/${flowId}`, multi_pay: reusable });
    };
  }

  function newPayment(order, key, requestId) {
    const now = new Date().toISOString();
    return {
      _key: key,
      content_id: order.cart_mandate_id,
      payment_request_id: order.payment_request_id,
      request_id: requestId,
      flow_id: order.flow_id,
      app_key: order.app_key,
      status: 'payment-required',
      status_reason: null,
      created_at: now,
      updated_at: now,
      deadline_time: order.contents.cart_expiry,
    };
  }

  const publicPayment = (p) => {
    const { _key, ...rest } = p; // eslint-disable-line no-unused-vars
    return rest;
  };

  router.post('/api/v1/merchant/orders', hmacAuth, createOrder(false));
  router.post('/api/v1/merchant/orders/reusable', hmacAuth, createOrder(true));

  router.get('/api/v1/merchant/payments', hmacAuth, (req, res) => {
    const keys = ['cart_mandate_id', 'payment_request_id', 'flow_id'].filter((k) => req.query[k]);
    if (keys.length !== 1) return fail(res, 400, 10001, 'exactly one query parameter required');
    const mine = Object.values(state.payments).filter((p) => p.app_key === req.hspApp.appKey && !state.orders[p.content_id].reusable);
    if (keys[0] === 'cart_mandate_id') return ok(res, mine.filter((p) => p.content_id === req.query.cart_mandate_id).map(publicPayment));
    const p = mine.find((x) => x[keys[0]] === req.query[keys[0]]);
    if (!p) return fail(res, 404, 10003, 'payment not found');
    ok(res, publicPayment(p));
  });

  router.get('/api/v1/merchant/payments/reusable', hmacAuth, (req, res) => {
    const keys = ['cart_mandate_id', 'flow_id', 'request_id'].filter((k) => req.query[k]);
    if (keys.length !== 1) return fail(res, 400, 10001, 'exactly one filter required');
    const mine = Object.values(state.payments).filter((p) => p.app_key === req.hspApp.appKey && state.orders[p.content_id].reusable);
    if (keys[0] === 'request_id') {
      const p = mine.find((x) => x.request_id === req.query.request_id);
      return p ? ok(res, publicPayment(p)) : fail(res, 404, 10003, 'payment not found');
    }
    const field = keys[0] === 'cart_mandate_id' ? 'content_id' : 'flow_id';
    const rows = mine.filter((p) => p[field] === req.query[keys[0]]).sort((a, b) => b.created_at.localeCompare(a.created_at));
    const page = Math.max(1, Number(req.query.page || 1));
    const size = Math.max(1, Math.min(100, Number(req.query.page_size || 20)));
    ok(res, { list: rows.slice((page - 1) * size, page * size).map(publicPayment), total: rows.length, page, page_size: size });
  });

  // ---------------- Checkout (payer side) ----------------
  const orderByFlow = (flowId) => state.orders[state.flows[flowId]];

  router.get('/flow/:flowId/data', (req, res) => {
    const order = orderByFlow(req.params.flowId);
    if (!order) return res.status(404).json({ error: 'flow not found' });
    const c = order.contents;
    const options = c.payment_request.method_data.map((m, i) => {
      const t = effectiveTotal(c, i);
      return { index: i, ...m.data, amount_due: fromMicros(t.total), additional: fromMicros(t.extra) };
    });
    const payments = Object.values(state.payments).filter((p) => p.content_id === order.cart_mandate_id)
      .sort((a, b) => b.created_at.localeCompare(a.created_at)).map(publicPayment);
    res.json({
      merchant_name: c.merchant_name,
      cart_mandate_id: order.cart_mandate_id,
      payment_request_id: order.payment_request_id,
      reusable: order.reusable,
      expired: Date.parse(c.cart_expiry) < Date.now(),
      cart_expiry: c.cart_expiry,
      display_items: c.payment_request.details.display_items || [],
      total: c.payment_request.details.total,
      modifiers: c.payment_request.details.modifiers || [],
      options,
      payments,
      redirect_url: order.redirect_url,
    });
  });

  // Simulates: wallet signs EIP-712 (EIP-3009 TransferWithAuthorization / Permit2), checkout submits PaymentMandate.
  router.post('/flow/:flowId/pay', (req, res) => {
    const order = orderByFlow(req.params.flowId);
    if (!order) return res.status(404).json({ error: 'flow not found' });
    const c = order.contents;
    if (Date.parse(c.cart_expiry) < Date.now()) return res.status(400).json({ error: 'cart mandate expired', code: 40001 });
    const methodIndex = Number(req.body.method_index || 0);
    const m = c.payment_request.method_data[methodIndex];
    if (!m) return res.status(400).json({ error: 'invalid method_index' });
    const payer = /^0x[0-9a-fA-F]{40}$/.test(req.body.payer_address || '') ? req.body.payer_address : `0x${crypto.randomBytes(20).toString('hex')}`;

    let p;
    const requestId = `req_${Date.now()}_${crypto.randomBytes(4).toString('hex')}`;
    if (order.reusable) {
      p = newPayment(order, requestId, requestId);
      state.payments[requestId] = p;
    } else {
      p = state.payments[order.payment_request_id];
      if (p.status !== 'payment-required' && p.status !== 'payment-failed') {
        return res.status(409).json({ error: `already ${p.status}`, code: 40001 });
      }
      p.request_id = requestId;
    }
    const token = findToken(m.data.network, m.data.coin);
    const t = effectiveTotal(c, methodIndex);
    const amt = fromMicros(t.total);
    Object.assign(p, {
      status: 'payment-submitted',
      status_reason: null,
      payer_address: payer,
      to_pay_address: m.data.pay_to,
      token: m.data.coin,
      token_address: m.data.contract_address,
      chain: `eip155:${m.data.chain_id}`,
      network: m.data.network,
      extra_protocol: token ? token.protocol : 'eip3009',
      product_amount: fromMicros(toMicros(c.payment_request.details.total.amount.value)),
      order_amount: amt,
      pay_amount: amt,
      usd_product_amount: fromMicros(toMicros(c.payment_request.details.total.amount.value)),
      usd_additional_amount: fromMicros(t.extra),
      usd_amount: amt,
      usd_pay_amount: amt,
      usd_amount_rate: '1',
      base_fee: '0.00',
      network_fee: '0.00',
      gas_fee: '0.00',
      gas_fee_amount: '0.000021',
      gas_fee_advanced: true,
      gas_limit: 100000,
      tx_signature: null,
      broadcast_at: null,
      included_at: null,
      completed_at: null,
      updated_at: new Date().toISOString(),
      _simulate_failure: !!req.body.simulate_failure,
    });
    save();
    runStateMachine(p._key);
    res.json({ ok: true, flow_id: order.flow_id, request_id: requestId, status: p.status });
  });

  function runStateMachine(key) {
    const step = (delay, fn) => setTimeout(() => { const p = state.payments[key]; if (p) { fn(p); p.updated_at = new Date().toISOString(); save(); } }, delay / speed);
    step(400, (p) => { p.status = 'payment-verified'; });
    step(900, (p) => { p.status = 'payment-processing'; p.broadcast_at = new Date().toISOString(); });
    step(1800, (p) => {
      if (p._simulate_failure) {
        p.status = 'payment-failed';
        p.status_reason = 'sandbox: simulated on-chain revert (insufficient balance)';
        return deliverWebhook(p);
      }
      p.status = 'payment-included';
      p.tx_signature = `0x${crypto.randomBytes(32).toString('hex')}`;
      p.included_at = new Date().toISOString();
      p.status_reason = 'Transaction included in block';
      deliverWebhook(p);
    });
    step(3200, (p) => { if (p.status === 'payment-included') { p.status = 'payment-safe'; p.status_reason = 'Safe confirmation depth reached'; deliverWebhook(p); } });
    step(4800, (p) => { if (p.status === 'payment-safe') { p.status = 'payment-finalized'; p.completed_at = new Date().toISOString(); p.status_reason = 'Block finalized'; deliverWebhook(p); } });
  }

  async function deliverWebhook(p, attempt = 1) {
    const appCfg = appsByKey[p.app_key];
    if (!appCfg || !appCfg.webhookUrl) return;
    const payload = {
      event_type: 'payment',
      payment_request_id: p.payment_request_id,
      request_id: p.request_id,
      cart_mandate_id: p.content_id,
      payer_address: p.payer_address,
      to_pay_address: p.to_pay_address,
      amount: p.pay_amount,
      order_amount: p.order_amount,
      product_amount: p.product_amount,
      pay_amount: p.pay_amount,
      usd_amount: p.usd_amount,
      gas_fee: p.gas_fee,
      gas_fee_amount: p.gas_fee_amount,
      gas_fee_advanced: p.gas_fee_advanced,
      network_fee: p.network_fee,
      service_fee: '0.00',
      base_fee: p.base_fee,
      token: p.token,
      token_address: p.token_address,
      chain: p.chain,
      network: p.network,
      status: p.status,
      created_at: p.created_at,
      status_reason: p.status_reason,
      ...(p.tx_signature ? { tx_signature: p.tx_signature, included_at: p.included_at } : {}),
      ...(p.completed_at ? { completed_at: p.completed_at } : {}),
    };
    const raw = JSON.stringify(payload);
    const ts = Math.floor(Date.now() / 1000);
    const sig = hmacHex(appCfg.appSecret, `${ts}.${raw}`);
    let result;
    try {
      const r = await fetch(appCfg.webhookUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Signature': `t=${ts},v1=${sig}` },
        body: raw,
        signal: AbortSignal.timeout(10000),
      });
      result = r.ok ? 'delivered' : `http ${r.status}`;
    } catch (e) {
      result = `error ${e.message}`;
    }
    state.webhooks.unshift({ at: new Date().toISOString(), request_id: p.request_id, status: p.status, attempt, result });
    state.webhooks = state.webhooks.slice(0, 200);
    save();
    if (result !== 'delivered' && attempt < 4) setTimeout(() => deliverWebhook(p, attempt + 1), 1000 * attempt * 2);
  }

  router.get('/flow/:flowId', (req, res) => {
    res.type('html').send(CHECKOUT_HTML);
  });

  router.get('/_state', (req, res) => res.json({
    orders: Object.keys(state.orders).length,
    payments: Object.keys(state.payments).length,
    webhooks: state.webhooks.slice(0, 50),
  }));

  return { router, state };
}

const CHECKOUT_HTML = `<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>HSP Checkout (Sandbox)</title>
<style>
:root{--bg:#0f1420;--card:#171e2e;--line:#263049;--tx:#e8ecf4;--mut:#8b96ad;--acc:#6366f1;--ok:#2fbf71;--warn:#f0b429;--bad:#ef4444}
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,system-ui,"Segoe UI","Apple SD Gothic Neo","Noto Sans KR",sans-serif;background:var(--bg);color:var(--tx);display:flex;justify-content:center;padding:24px 16px}
.wrap{width:100%;max-width:460px}.banner{background:#3a2a00;color:var(--warn);border:1px solid #6b5000;border-radius:8px;padding:8px 12px;font-size:12px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;margin-bottom:12px}
h1{font-size:15px;margin:0 0 2px;color:var(--mut);font-weight:500}.merchant{font-size:20px;font-weight:700;margin-bottom:14px}
.row{display:flex;justify-content:space-between;padding:6px 0;font-size:14px}.row.mut{color:var(--mut)}.row.total{border-top:1px solid var(--line);margin-top:6px;padding-top:12px;font-weight:700;font-size:17px}
.opt{display:flex;align-items:center;gap:10px;border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:8px 0;cursor:pointer;font-size:14px}
.opt input{accent-color:var(--acc)}.opt .r{margin-left:auto;font-weight:600}
label.s{display:block;font-size:12px;color:var(--mut);margin:12px 0 4px}input.t{width:100%;background:#0c111b;border:1px solid var(--line);color:var(--tx);border-radius:8px;padding:9px;font-family:ui-monospace,monospace;font-size:12px}
button{width:100%;border:0;border-radius:10px;padding:13px;font-size:15px;font-weight:700;cursor:pointer;background:var(--acc);color:#fff;margin-top:14px}
button.sec{background:transparent;border:1px solid var(--line);color:var(--mut);font-weight:500;font-size:13px;padding:9px;margin-top:8px}
button:disabled{opacity:.5;cursor:default}
pre{background:#0c111b;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:11px;overflow:auto;color:#b9c3d8;max-height:180px}
.steps{list-style:none;padding:0;margin:0}.steps li{padding:6px 0;font-size:13px;color:var(--mut);display:flex;gap:8px;align-items:center}
.steps li.done{color:var(--ok)}.steps li.cur{color:var(--tx);font-weight:600}.steps li.bad{color:var(--bad)}
.dot{width:8px;height:8px;border-radius:50%;background:currentColor;flex:none}.small{font-size:12px;color:var(--mut);word-break:break-all}
details summary{cursor:pointer;font-size:12px;color:var(--mut);margin-top:10px}
</style></head><body><div class="wrap">
<div class="banner">HSP SANDBOX · 실제 자금 이동 없음 · HashKey Merchant 체크아웃 흐름을 재현합니다</div>
<div class="card" id="cart"><h1>결제 요청</h1><div class="merchant" id="mname">…</div><div id="items"></div></div>
<div class="card" id="payCard"><h1>결제 수단 (x402 v2)</h1><div id="opts"></div>
<label class="s">지갑 주소 (시뮬레이션)</label><input class="t" id="payer">
<details><summary>EIP-712 서명 데이터 미리보기</summary><pre id="typed"></pre></details>
<button id="payBtn">지갑으로 서명하고 결제</button>
<button class="sec" id="failBtn">실패 시나리오로 결제(테스트)</button></div>
<div class="card" id="statusCard" style="display:none"><h1>결제 진행 상태</h1><ul class="steps" id="steps"></ul>
<div class="small" id="txinfo"></div><button id="backBtn" style="display:none">가맹점으로 돌아가기</button></div>
</div>
<script>
const flowId = location.pathname.split('/').filter(Boolean).pop();
const base = location.pathname.replace(/\\/flow\\/.*$/, '');
const STEPS=['payment-submitted','payment-verified','payment-processing','payment-included','payment-safe','payment-finalized'];
const LABEL={'payment-submitted':'Payment Mandate 제출','payment-verified':'서명 검증','payment-processing':'트랜잭션 브로드캐스트','payment-included':'블록 포함','payment-safe':'안전 확인 깊이 도달','payment-finalized':'최종 확정'};
let data, sel=0, watching=false, redirected=false;
const $=id=>document.getElementById(id);
function addr(){let a=localStorage.getItem('hsp_sbx_wallet');if(!a){a='0x'+[...crypto.getRandomValues(new Uint8Array(20))].map(b=>b.toString(16).padStart(2,'0')).join('');localStorage.setItem('hsp_sbx_wallet',a)}return a}
function typed(){const o=data.options[sel];const now=Math.floor(Date.now()/1000);return {types:{TransferWithAuthorization:[{name:'from',type:'address'},{name:'to',type:'address'},{name:'value',type:'uint256'},{name:'validAfter',type:'uint256'},{name:'validBefore',type:'uint256'},{name:'nonce',type:'bytes32'}]},primaryType:'TransferWithAuthorization',domain:{name:o.coin==='USDC'?'USD Coin':'Tether USD',version:'2',chainId:o.chain_id,verifyingContract:o.contract_address},message:{from:$('payer').value,to:o.pay_to,value:String(Math.round(parseFloat(o.amount_due)*1e6)),validAfter:0,validBefore:now+3600,nonce:'0x…'}}}
function render(){
  $('mname').textContent=data.merchant_name;
  let h='';for(const it of data.display_items)h+='<div class="row"><span>'+esc(it.label)+'</span><span>$'+it.amount.value+'</span></div>';
  h+='<div class="row mut"><span>상품 합계</span><span>$'+data.total.amount.value+'</span></div>';
  const o=data.options[sel];if(parseFloat(o.additional)>0){for(const m of data.modifiers)for(const a of m.additional_display_items)h+='<div class="row mut"><span>'+esc(a.label)+'</span><span>$'+a.amount.value+'</span></div>'}
  h+='<div class="row total"><span>결제 금액</span><span>'+o.amount_due+' '+o.coin+'</span></div><div class="small">주문 '+esc(data.cart_mandate_id)+' · 만료 '+new Date(data.cart_expiry).toLocaleString()+'</div>';
  $('items').innerHTML=h;
  $('opts').innerHTML=data.options.map(o=>'<label class="opt"><input type="radio" name="m" value="'+o.index+'" '+(o.index===sel?'checked':'')+'> '+o.coin+' · '+o.network+' ('+o.chain_id+')<span class="r">'+o.amount_due+'</span></label>').join('');
  document.querySelectorAll('input[name=m]').forEach(r=>r.onchange=()=>{sel=+r.value;render()});
  $('typed').textContent=JSON.stringify(typed(),null,2);
}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function load(){const r=await fetch(base+'/flow/'+flowId+'/data');if(!r.ok){document.body.innerHTML='<p style="padding:40px">결제 흐름을 찾을 수 없습니다.</p>';return}data=await r.json();
  const latest=data.payments[0];
  if(data.expired){$('payBtn').disabled=true;$('payBtn').textContent='만료된 주문'}
  if(!data.reusable&&latest&&latest.status!=='payment-required'){$('payCard').style.display='none';showStatus(latest)}
  render()}
async function pay(fail){
  $('payBtn').disabled=true;$('failBtn').disabled=true;$('payBtn').textContent='서명 중…';
  await new Promise(r=>setTimeout(r,500));
  const r=await fetch(base+'/flow/'+flowId+'/pay',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({method_index:sel,payer_address:$('payer').value,simulate_failure:fail})});
  const j=await r.json();if(!r.ok){alert(j.error||'결제 실패');$('payBtn').disabled=false;$('failBtn').disabled=false;$('payBtn').textContent='지갑으로 서명하고 결제';return}
  $('payCard').style.display='none';watch(j.request_id)}
function showStatus(p){
  $('statusCard').style.display='block';
  const failed=p.status==='payment-failed';const cur=STEPS.indexOf(p.status);
  $('steps').innerHTML=STEPS.map((s,i)=>{let c='';if(failed){c=i<3?'done':(i===3?'bad':'')}else c=i<cur?'done':(i===cur?(s==='payment-finalized'?'done':'cur'):'');return '<li class="'+c+'"><span class="dot"></span>'+LABEL[s]+(failed&&i===3?' — 실패':'')+'</li>'}).join('');
  $('txinfo').innerHTML=(p.tx_signature?'tx: '+p.tx_signature+'<br>':'')+(p.status_reason?esc(p.status_reason):'');
  if(data.redirect_url&&(p.status==='payment-included'||p.status==='payment-safe'||p.status==='payment-finalized'||failed)){
    const b=$('backBtn');b.style.display='block';const u=new URL(data.redirect_url);u.searchParams.set('flow_id',flowId);u.searchParams.set('status',p.status);b.onclick=()=>{location.href=u.toString()};
  }
}
async function watch(reqId){
  for(;;){const r=await fetch(base+'/flow/'+flowId+'/data');data=await r.json();const p=data.payments.find(x=>x.request_id===reqId)||data.payments[0];if(p)showStatus(p);
    if(!p||p.status==='payment-finalized'||p.status==='payment-failed')break;await new Promise(r=>setTimeout(r,600))}
  if(window.opener){try{window.opener.postMessage({type:'hsp-checkout',flow_id:flowId},'*')}catch(e){}}
}
$('payer').value=addr();$('payer').oninput=render;
$('payBtn').onclick=()=>pay(false);$('failBtn').onclick=()=>pay(true);
load();
</script></body></html>`;

module.exports = { createSandboxGateway };
