'use strict';
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const api = async (url, opts = {}) => {
  const r = await fetch(url, { ...opts, headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) } });
  const body = await r.json().catch(() => ({}));
  return { status: r.status, body };
};
const fmtTime = (s) => (s ? new Date(s).toLocaleString('ko-KR', { hour12: false }) : '');

const HSP_LABEL = {
  'payment-required': '결제 대기', 'payment-submitted': '서명 제출', 'payment-verified': '서명 검증',
  'payment-processing': '체인 처리중', 'payment-included': '블록 포함', 'payment-safe': '안전 확인', 'payment-finalized': '최종 확정', 'payment-failed': '결제 실패',
};
const INV_LABEL = {
  payment_required: ['결제 필요', 'mut'], payment_pending: ['결제 진행', 'info'], paid: ['결제 확정', 'info'], executing: ['실행중', 'info'],
  completed: ['완료', 'ok'], execution_failed: ['실행 실패', 'bad'], payment_failed: ['결제 실패', 'bad'], expired: ['만료', 'mut'], payment_mismatch: ['금액 불일치', 'bad'],
};
const hspChip = (s) => {
  if (!s) return '<span class="st mut">-</span>';
  const cls = s === 'payment-failed' ? 'bad' : ['payment-included', 'payment-safe', 'payment-finalized'].includes(s) ? 'ok' : s === 'payment-required' ? 'mut' : 'info';
  return `<span class="st ${cls}">${HSP_LABEL[s] || s}</span>`;
};
const invChip = (s) => { const [l, c] = INV_LABEL[s] || [s, 'mut']; return `<span class="st ${c}">${l}</span>`; };

let config; let agents = []; let current = null;

// ---------- navigation ----------
function show(view) {
  document.querySelectorAll('#nav button').forEach((b) => b.classList.toggle('on', b.dataset.v === view));
  document.querySelectorAll('main > section').forEach((s) => s.classList.toggle('hidden', s.id !== `v-${view}`));
  if (view === 'history') loadHistory();
  if (view === 'ledger') loadLedger();
  if (view === 'events') loadEvents();
  if (view === 'market') loadAgents();
}
$('nav').onclick = (e) => { if (e.target.dataset.v) show(e.target.dataset.v); };

// ---------- market ----------
async function loadAgents() {
  agents = (await api(`/api/agents?q=${encodeURIComponent($('q').value)}`)).body;
  $('agents').innerHTML = agents.map((a) => `
    <div class="card agent" data-id="${a.id}">
      <div class="top"><span class="chip">${esc(a.category)}</span><span class="chip">${a.kind === 'http' ? '외부 공급자' : '기본 탑재'}</span></div>
      <h3>${esc(a.name)}</h3>
      <p>${esc(a.description)}</p>
      <div class="price">$${a.price_usd}<small> / 회 · 결제 $${a.total_usd} (수수료 포함)</small></div>
      <div class="meta"><span>${esc(a.provider)}</span><span>${a.calls || 0}회 호출${a.avg_ms != null ? ` · 평균 ${a.avg_ms}ms` : ''}</span></div>
    </div>`).join('') || '<p class="mut">검색 결과가 없습니다.</p>';
}
$('agents').onclick = (e) => { const c = e.target.closest('.agent'); if (c) openConsole(c.dataset.id); };
let qTimer; $('q').oninput = () => { clearTimeout(qTimer); qTimer = setTimeout(loadAgents, 200); };

// ---------- console ----------
const steps = [
  { t: '에이전트 호출', d: '결제 정보 없이 호출 → 서버가 입력을 고정하고 HSP 주문(Cart Mandate)을 생성' },
  { t: 'HSP 결제', d: 'HSP 체크아웃에서 지갑 서명(EIP-712 Payment Mandate)' },
  { t: '결제 확정 대기', d: '웹훅(HMAC 검증) + 폴링으로 결제 상태 추적' },
  { t: '결제 증빙으로 재호출', d: 'X-HSP-Payment 헤더로 같은 호출 재시도 → 실행 결과와 영수증' },
];
let stepState = []; let runToken = 0;
function renderSteps() {
  $('c-steps').innerHTML = steps.map((s, i) => {
    const st = stepState[i] || {};
    return `<li class="step ${st.cls || ''}"><div class="num">${st.cls === 'done' ? '✓' : st.cls === 'bad' ? '!' : i + 1}</div>
      <div class="body"><div class="t">${s.t}</div><div class="d">${st.html || s.d}</div></div></li>`;
  }).join('');
}
function setStep(i, cls, html) { stepState[i] = { cls, html }; renderSteps(); }

function openConsole(id) {
  current = agents.find((a) => a.id === id);
  if (!current) return;
  $('c-title').textContent = current.name;
  $('c-desc').textContent = current.description;
  $('c-price').textContent = `$${current.price_usd} + 수수료 → $${current.total_usd}`;
  $('c-input').value = JSON.stringify(current.sample_input || {}, null, 2);
  stepState = []; renderSteps();
  show('console');
}
$('c-sample').onclick = () => { if (current) $('c-input').value = JSON.stringify(current.sample_input || {}, null, 2); };

$('c-run').onclick = async () => {
  if (!current) return alert('마켓에서 에이전트를 선택하세요.');
  let input;
  try { input = JSON.parse($('c-input').value); } catch { return alert('입력 JSON 형식이 올바르지 않습니다.'); }
  const my = ++runToken;
  stepState = []; setStep(0, 'cur', '호출 중…');
  $('c-run').disabled = true;
  try {
    const r = await api(`/api/agents/${current.id}/invoke`, { method: 'POST', headers: { 'X-Consumer': $('c-consumer').value || 'web-user' }, body: JSON.stringify({ input }) });
    if (r.status !== 402) { setStep(0, 'bad', `예상치 못한 응답 ${r.status}<pre>${esc(JSON.stringify(r.body, null, 2))}</pre>`); return; }
    const p = r.body.payment;
    setStep(0, 'done', `<span class="st warn">HTTP 402 Payment Required</span> invocation <span class="mono">${r.body.invocation_id}</span><pre>${esc(JSON.stringify(r.body, null, 2))}</pre>`);
    const sbx = config.hsp.mode === 'sandbox';
    setStep(1, 'cur', `<div class="kv"><div>결제 금액</div><div><b>$${p.amount}</b> (공급가 $${p.breakdown.price} + 수수료 $${p.breakdown.platform_fee})</div>
      <div>결제 수단</div><div>${p.accepts.join(', ')}</div><div>확정 기준</div><div>${HSP_LABEL[p.confirmation_required]} (${p.confirmation_required})</div>
      <div>cart_mandate_id</div><div class="mono">${p.cart_mandate_id}</div></div>
      <div class="row" style="margin-top:10px"><a class="btn navy" style="text-decoration:none" id="c-pay" href="${esc(p.payment_url)}" target="hsp_checkout">HSP 체크아웃 열기</a>
      ${sbx ? '<span class="small mut">샌드박스: 체크아웃에서 시뮬레이션 지갑으로 서명합니다.</span>' : ''}</div>`);
    setStep(2, '', '체크아웃에서 서명하면 자동으로 진행됩니다.');
    await waitPaid(r.body.invocation_id, my, input);
  } finally {
    if (my === runToken) $('c-run').disabled = false;
  }
};

async function waitPaid(invId, my, input) {
  let nudged = false;
  const onMsg = (e) => { if (e.data && e.data.type === 'hsp-checkout') nudged = true; };
  window.addEventListener('message', onMsg);
  try {
    for (let i = 0; i < 600 && my === runToken; i++) {
      const inv = (await api(`/api/invocations/${invId}?refresh=1`)).body;
      const hs = inv.hsp.status;
      if (hs && hs !== 'payment-required') setStep(1, 'done', `지갑 서명 완료 · payer <span class="mono">${esc(inv.hsp.payer_address || '')}</span>`);
      setStep(2, ['payment_failed', 'expired', 'payment_mismatch'].includes(inv.status) ? 'bad' : (inv.status === 'paid' ? 'done' : 'cur'),
        `HSP 상태 ${hspChip(hs)} · 필요 ${HSP_LABEL[inv.confirmation_level]}${inv.hsp.tx_signature ? `<br><span class="mono small break">tx ${inv.hsp.tx_signature}</span>` : ''}${inv.hsp.status_reason ? `<br><span class="small">${esc(inv.hsp.status_reason)}</span>` : ''}`);
      if (['payment_failed', 'expired', 'payment_mismatch'].includes(inv.status)) {
        setStep(3, 'bad', `${invChip(inv.status)} 결제가 완료되지 않아 실행하지 않았습니다. 다시 호출하면 새 주문이 생성됩니다.`);
        return;
      }
      if (inv.status === 'paid' || inv.status === 'completed') {
        setStep(3, 'cur', '재호출 중…');
        const r = await api(`/api/agents/${current.id}/invoke`, { method: 'POST', headers: { 'X-HSP-Payment': invId }, body: JSON.stringify({ input }) });
        setStep(3, r.status === 200 ? 'done' : 'bad', `<span class="st ${r.status === 200 ? 'ok' : 'bad'}">HTTP ${r.status}</span> ${invChip(r.body.status)}
          <pre>${esc(JSON.stringify(r.body.result ?? r.body.error, null, 2))}</pre>
          <details><summary class="small mut" style="cursor:pointer;margin-top:6px">영수증</summary><pre>${esc(JSON.stringify(r.body.receipt, null, 2))}</pre></details>`);
        return;
      }
      await new Promise((res) => setTimeout(res, nudged ? 400 : 1200));
    }
  } finally {
    window.removeEventListener('message', onMsg);
  }
}

// ---------- history ----------
async function loadHistory() {
  const list = (await api('/api/invocations')).body;
  $('h-rows').innerHTML = list.map((i) => `<tr class="click" data-id="${i.id}">
    <td class="small">${fmtTime(i.created_at)}</td><td>${esc(i.agent_name)}</td><td class="small">${esc(i.consumer)}</td>
    <td>$${i.total_usd}</td><td>${hspChip(i.hsp && i.hsp.status)}</td><td>${invChip(i.status)}</td>
    <td class="mono small">${i.hsp && i.hsp.tx_signature ? `${i.hsp.tx_signature.slice(0, 10)}…` : ''}</td></tr>`).join('') || '<tr><td colspan="7" class="mut">호출 내역이 없습니다.</td></tr>';
}
$('h-rows').onclick = async (e) => {
  const tr = e.target.closest('tr[data-id]'); if (!tr) return;
  const inv = (await api(`/api/invocations/${tr.dataset.id}`)).body;
  const d = $('h-detail'); d.classList.remove('hidden');
  d.innerHTML = `<b>${esc(inv.agent_name)}</b> <span class="mono small">${inv.id}</span>
    <div class="console" style="margin-top:10px"><div><div class="small mut">입력 (sha256 ${inv.input_hash.slice(0, 16)}…)</div><pre>${esc(JSON.stringify(inv.input, null, 2))}</pre>
    <div class="small mut" style="margin-top:8px">결과</div><pre>${esc(JSON.stringify(inv.result ?? inv.error ?? null, null, 2))}</pre></div>
    <div><div class="small mut">영수증</div><pre>${esc(JSON.stringify(inv.receipt, null, 2))}</pre>
    ${inv.hsp.payment_url && ['payment_required', 'payment_pending'].includes(inv.status) ? `<button class="btn navy" style="margin-top:8px" onclick="window.open('${inv.hsp.payment_url}','hsp_checkout','width=500,height=820')">결제하기</button>` : ''}</div></div>`;
  d.scrollIntoView({ behavior: 'smooth' });
};

// ---------- ledger ----------
async function loadLedger() {
  const l = (await api('/api/ledger')).body;
  const t = l.totals;
  $('l-kpis').innerHTML = [
    ['유료 호출', `${t.paid_calls}건`], ['총 결제액', `$${t.gross_usd}`], ['플랫폼 수수료', `$${t.platform_fees_usd}`],
    ['공급자 지급 예정', `$${t.provider_payable_usd}`], ['결제 대기', `${t.pending_payments}건`],
  ].map(([k, v]) => `<div class="card kpi"><div class="l">${k}</div><div class="v">${v}</div></div>`).join('');
  $('l-prov').innerHTML = l.providers.map((p) => `<tr><td>${esc(p.provider)}</td><td>${p.calls}</td><td>$${p.sales}</td><td><b>$${p.payable}</b></td></tr>`).join('') || '<tr><td colspan="4" class="mut">없음</td></tr>';
  $('l-agents').innerHTML = l.agents.map((a) => `<tr><td>${esc(a.agent_name)}</td><td>${a.calls}</td><td>$${a.revenue}</td><td>$${a.fees}</td></tr>`).join('') || '<tr><td colspan="4" class="mut">없음</td></tr>';
}

// ---------- register ----------
$('r-example').onclick = () => {
  $('r-name').value = '단위 변환 에이전트';
  $('r-provider').value = 'ACME Engineering';
  $('r-category').value = '유틸리티';
  $('r-price').value = '0.02';
  $('r-endpoint').value = `${location.origin}/examples/unit-convert`;
  $('r-desc').value = '길이·질량 단위를 변환합니다 (외부 공급자 HTTP 엔드포인트 예시).';
  $('r-sample').value = JSON.stringify({ value: 12, from: 'in', to: 'mm' }, null, 2);
};
$('r-submit').onclick = async () => {
  let sample = {};
  try { sample = $('r-sample').value.trim() ? JSON.parse($('r-sample').value) : {}; } catch { return alert('샘플 입력 JSON 오류'); }
  const r = await api('/api/agents', { method: 'POST', body: JSON.stringify({
    name: $('r-name').value, provider: $('r-provider').value, category: $('r-category').value,
    price_usd: $('r-price').value, endpoint: $('r-endpoint').value, description: $('r-desc').value, sample_input: sample,
  }) });
  $('r-msg').innerHTML = r.status === 201 ? `<span class="st ok">등록됨</span> ${esc(r.body.id)}` : `<span class="st bad">${esc(r.body.error)}</span>`;
};

// ---------- events ----------
async function loadEvents() {
  const ev = (await api('/api/events')).body;
  $('e-rows').innerHTML = ev.map((e) => {
    const { at, type, ...rest } = e;
    const cls = type.includes('error') || type.includes('rejected') || type.includes('mismatch') ? 'bad' : type.startsWith('webhook') ? 'ok' : type.startsWith('hsp') ? 'info' : 'mut';
    return `<tr><td class="small">${fmtTime(at)}</td><td><span class="st ${cls}">${type}</span></td><td class="mono small break">${esc(JSON.stringify(rest))}</td></tr>`;
  }).join('');
}

// ---------- boot ----------
(async () => {
  config = (await api('/api/config')).body;
  const m = $('mode');
  m.textContent = config.hsp.mode === 'sandbox' ? `HSP SANDBOX · ${config.hsp.methods.join(', ')}` : `HSP LIVE · ${config.hsp.methods.join(', ')}`;
  m.className = `badge ${config.hsp.mode === 'sandbox' ? 'sbx' : 'live'}`;
  m.title = `base ${config.hsp.baseUrl}\npay_to ${config.hsp.payTo}\napp_key ${config.hsp.appKey}`;
  renderSteps();
  loadAgents();
  setInterval(() => {
    const v = document.querySelector('#nav button.on').dataset.v;
    if (v === 'history') loadHistory();
    if (v === 'events') loadEvents();
    if (v === 'ledger') loadLedger();
  }, 3000);
})();
