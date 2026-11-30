#!/usr/bin/env node
'use strict';
// Example consumer agent: calls a paid agent, handles HTTP 402 (HSP), pays, retries, prints the result.
//   node scripts/consumer-agent.js [agentId] [jsonInput]
// Sandbox: signs automatically through the sandbox checkout (simulated delegated wallet).
// Live: prints payment_url and waits until a human signs in the HSP checkout.
const MARKET = process.env.MARKET_URL || 'http://localhost:4100';
const agentId = process.argv[2] || 'csv-validator';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function invoke(input, paymentRef) {
  const headers = { 'Content-Type': 'application/json', 'X-Consumer': 'consumer-agent-demo' };
  if (paymentRef) headers['X-HSP-Payment'] = paymentRef;
  const r = await fetch(`${MARKET}/api/agents/${agentId}/invoke`, { method: 'POST', headers, body: JSON.stringify({ input }) });
  return { status: r.status, body: await r.json() };
}

(async () => {
  const cfg = await (await fetch(`${MARKET}/api/config`)).json();
  const agent = await (await fetch(`${MARKET}/api/agents/${agentId}`)).json();
  const input = process.argv[3] ? JSON.parse(process.argv[3]) : agent.sample_input;
  console.log(`▶ ${agent.name} 호출 (가격 $${agent.price_usd}, 결제 $${agent.total_usd}, HSP ${cfg.hsp.mode})`);

  let res = await invoke(input);
  if (res.status !== 402) throw new Error(`expected 402, got ${res.status}: ${JSON.stringify(res.body)}`);
  const pay = res.body.payment;
  console.log(`← 402 Payment Required  cart_mandate_id=${pay.cart_mandate_id}  amount=$${pay.amount}  confirm>=${pay.confirmation_required}`);
  console.log(`  payment_url: ${pay.payment_url}`);

  // budget guard for the autonomous agent
  const MAX = Number(process.env.MAX_PER_CALL_USD || 1);
  if (Number(pay.amount) > MAX) throw new Error(`amount ${pay.amount} exceeds per-call budget ${MAX}`);

  if (cfg.hsp.mode === 'sandbox') {
    const r = await fetch(`${pay.payment_url}/pay`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ method_index: 0 }) });
    console.log(`→ 위임 지갑 서명(샌드박스) 제출: ${(await r.json()).status}`);
  } else {
    console.log('→ 위 payment_url에서 지갑 서명을 완료하세요. 결제 확정을 기다립니다…');
  }

  const ref = res.body.retry.value;
  for (let i = 0; i < 120; i++) {
    await sleep(1000);
    res = await invoke(input, ref);
    if (res.status === 402) {
      process.stdout.write(`  · ${res.body.error} (${res.body.payment.hsp_status})\n`);
      if (['payment_failed', 'payment_expired', 'payment_mismatch'].includes(res.body.error)) process.exit(2);
      continue;
    }
    console.log(`← ${res.status} ${res.body.status}`);
    console.log('결과:', JSON.stringify(res.body.result, null, 2));
    console.log('영수증:', JSON.stringify(res.body.receipt, null, 2));
    return;
  }
  throw new Error('timeout waiting for payment');
})().catch((e) => { console.error('✖', e.message); process.exit(1); });
