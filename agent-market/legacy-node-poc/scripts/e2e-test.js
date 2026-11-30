#!/usr/bin/env node
'use strict';
// E2E checks against a running server in HSP sandbox mode:  npm start  &&  npm test
const path = require('path');
const fs = require('fs');
const { HspClient } = require('../src/hsp/client');
const { parseMethodList } = require('../src/hsp/networks');
const { generateMerchantKeyPair } = require('../src/hsp/crypto');

const BASE = process.env.MARKET_URL || 'http://localhost:4100';
const cred = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'data', 'hsp-sandbox-credentials.json'), 'utf8'));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let pass = 0; let fail = 0;
const check = (name, cond, extra = '') => { if (cond) { pass++; console.log(`  ✔ ${name}`); } else { fail++; console.log(`  ✖ ${name} ${extra}`); } };

const mk = (over = {}) => new HspClient({
  mode: 'sandbox', baseUrl: `${BASE}/hsp-sandbox`, appKey: cred.appKey, appSecret: cred.appSecret,
  merchantPrivateKeyPem: cred.merchantPrivateKeyPem, merchantName: 'E2E', payTo: cred.payTo,
  methods: parseMethodList('hashkey-testnet:USDC,hashkey-testnet:USDT'), ...over,
});
const uid = () => `${Date.now()}${Math.random().toString(16).slice(2, 6)}`;
const invoke = async (agent, input, ref) => {
  const r = await fetch(`${BASE}/api/agents/${agent}/invoke`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Consumer': 'e2e', ...(ref ? { 'X-HSP-Payment': ref } : {}) },
    body: JSON.stringify({ input }),
  });
  return { status: r.status, body: await r.json() };
};

(async () => {
  console.log('HSP gateway (sandbox) — spec conformance');
  const good = mk();
  const id = uid();
  const contents = good.buildCartContents({ cartId: `E2E-${id}`, paymentRequestId: `E2EPR-${id}`, items: [{ label: 'A', amount: '1.20' }, { label: 'B', amount: '0.30' }], fees: [{ label: 'fee', amount: '0.15' }] });
  const order = await good.createOrder({ contents });
  check('create one-time order', order.payment_url && order.multi_pay === false);

  try { await good.createOrder({ contents }); check('duplicate cart_mandate_id rejected', false); } catch (e) { check('duplicate cart_mandate_id rejected (40001)', e.code === 40001); }

  try { await mk({ appSecret: 'wrong' }).getPayment({ payment_request_id: `E2EPR-${id}` }); check('bad HMAC rejected', false); } catch (e) { check('bad HMAC rejected (10002)', e.code === 10002); }

  const other = generateMerchantKeyPair();
  try {
    const c2 = good.buildCartContents({ cartId: `E2E-${uid()}`, paymentRequestId: `E2EPR-${uid()}`, items: [{ label: 'A', amount: '1' }] });
    await mk({ merchantPrivateKeyPem: other.privateKeyPem }).createOrder({ contents: c2 });
    check('JWT signed by unknown key rejected', false);
  } catch (e) { check('JWT signed by unknown key rejected (10002)', e.code === 10002); }

  try {
    const c3 = good.buildCartContents({ cartId: `E2E-${uid()}`, paymentRequestId: `E2EPR-${uid()}`, items: [{ label: 'A', amount: '1' }] });
    const jwt = good.signMerchantAuthorization(c3);
    c3.payment_request.details.total.amount.value = '0.01'; // tamper after signing
    c3.payment_request.details.display_items[0].amount.value = '0.01';
    await good.request('POST', '/merchant/orders', { body: { cart_mandate: { contents: c3, merchant_authorization: jwt } } });
    check('tampered cart (cart_hash mismatch) rejected', false);
  } catch (e) { check('tampered cart (cart_hash mismatch) rejected', e.code === 10001); }

  try {
    const c4 = good.buildCartContents({ cartId: `E2E-${uid()}`, paymentRequestId: `E2EPR-${uid()}`, items: [{ label: 'A', amount: '1' }] });
    c4.payment_request.details.total.amount.value = '2.00';
    await good.createOrder({ contents: c4 });
    check('display_items sum != total rejected', false);
  } catch (e) { check('display_items sum != total rejected (10001)', e.code === 10001); }

  const byCart = await good.getPayment({ cart_mandate_id: `E2E-${id}` });
  check('query by cart_mandate_id returns array', Array.isArray(byCart) && byCart[0].status === 'payment-required');

  // nonce replay
  const fullPath = '/api/v1/merchant/payments';
  const q = `payment_request_id=E2EPR-${id}`;
  const h = good.signRequest('GET', fullPath, q, '');
  const r1 = await fetch(`${BASE}/hsp-sandbox${fullPath}?${q}`, { headers: h });
  const r2 = await fetch(`${BASE}/hsp-sandbox${fullPath}?${q}`, { headers: h });
  check('nonce replay rejected', r1.status === 200 && r2.status === 401);

  console.log('Agent market — pay-per-call flow');
  const bad = await fetch(`${BASE}/webhooks/hsp`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Signature': `t=${Math.floor(Date.now() / 1000)},v1=deadbeef` }, body: '{"event_type":"payment"}' });
  check('forged webhook rejected', bad.status === 401);

  let r = await invoke('keywords', { text: 'stablecoin 결제 stablecoin 정산 수수료' });
  check('first call returns 402', r.status === 402 && r.body.payment.payment_url);
  const ref = r.body.retry.value;
  r = await invoke('keywords', {}, ref);
  check('retry before payment still 402 (pending)', r.status === 402 && r.body.error === 'payment_pending');
  await fetch(`${r.body.payment.payment_url}/pay`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"method_index":0}' });
  await sleep(2600);
  r = await invoke('keywords', {}, ref);
  check('retry after payment-included returns 200', r.status === 200 && r.body.result.keywords[0].word === 'stablecoin', JSON.stringify(r.body).slice(0, 200));
  r = await invoke('keywords', {}, ref);
  check('second retry is cached (idempotent)', r.status === 200 && r.body.cached === true);

  r = await invoke('summarizer', { text: '실패 시나리오 테스트 문장입니다. 두 번째 문장입니다.' });
  const ref2 = r.body.retry.value;
  await fetch(`${r.body.payment.payment_url}/pay`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"simulate_failure":true}' });
  await sleep(2600);
  r = await invoke('summarizer', {}, ref2);
  check('failed payment → 402 payment_failed, not executed', r.status === 402 && r.body.error === 'payment_failed');

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
