'use strict';
// Built-in demo agents. Deterministic (no external LLM) so the payment flow is the focus.

const STOP = new Set(('the a an and or of to in for on with is are was were be by as at it this that from ' +
  '이 그 저 것 수 등 및 의 를 을 에 에서 으로 로 와 과 는 은 가 이다 있다 하는 한다 했다 위한 대한 통해 있는 하고').split(' '));

function sentences(text) {
  return String(text).replace(/\s+/g, ' ').split(/(?<=[.!?。])\s+|(?<=다\.)\s*|\n+/).map((s) => s.trim()).filter((s) => s.length > 5);
}

function tokens(text) {
  return String(text).toLowerCase()
    .replace(/[^\p{L}\p{N}\s-]/gu, ' ')
    .split(/\s+/)
    .map((w) => w.replace(/(은|는|이|가|을|를|에|의|와|과|로|으로|에서|도|만)$/u, ''))
    .filter((w) => w.length > 1 && !STOP.has(w));
}

function summarize({ text, sentences: n = 3 }) {
  if (!text) throw new Error('input.text is required');
  const sents = sentences(text);
  const freq = {};
  for (const w of tokens(text)) freq[w] = (freq[w] || 0) + 1;
  const scored = sents.map((s, i) => {
    const ws = tokens(s);
    const score = ws.reduce((a, w) => a + (freq[w] || 0), 0) / Math.max(4, ws.length) + (i === 0 ? 0.5 : 0);
    return { s, i, score };
  });
  const top = scored.sort((a, b) => b.score - a.score).slice(0, Math.max(1, Number(n))).sort((a, b) => a.i - b.i);
  return {
    summary: top.map((x) => x.s).join(' '),
    sentence_count: sents.length,
    compression: `${Math.round((top.map((x) => x.s).join(' ').length / String(text).length) * 100)}%`,
  };
}

function keywords({ text, top = 8 }) {
  if (!text) throw new Error('input.text is required');
  const freq = {};
  for (const w of tokens(text)) freq[w] = (freq[w] || 0) + 1;
  return {
    keywords: Object.entries(freq).sort((a, b) => b[1] - a[1] || b[0].length - a[0].length)
      .slice(0, Number(top)).map(([word, count]) => ({ word, count })),
  };
}

function parseCsv(csv) {
  const lines = String(csv).trim().split(/\r?\n/).filter(Boolean);
  const header = lines.shift().split(',').map((h) => h.trim().toLowerCase());
  return { header, rows: lines.map((l) => l.split(',').map((c) => c.trim())) };
}

// Generic CSV validator: required columns, empty cells, duplicate keys, numeric columns.
function csvValidate({ csv, required = [], key = '', numeric = [] }) {
  if (!csv) throw new Error('input.csv is required');
  const { header, rows } = parseCsv(csv);
  const col = (n) => header.indexOf(String(n).toLowerCase());
  const req = (Array.isArray(required) ? required : String(required).split(',')).map((c) => c.trim().toLowerCase()).filter(Boolean);
  const nums = (Array.isArray(numeric) ? numeric : String(numeric).split(',')).map((c) => c.trim().toLowerCase()).filter(Boolean);
  const missingCols = req.filter((c) => col(c) < 0);
  if (missingCols.length) return { valid: false, issues: [{ row: 0, severity: 'error', message: `필수 컬럼 누락: ${missingCols.join(', ')}` }] };
  const issues = [];
  const seen = new Map();
  rows.forEach((r, i) => {
    const rowNo = i + 2;
    if (r.length !== header.length) issues.push({ row: rowNo, severity: 'warn', message: `컬럼 수 불일치 (${r.length}/${header.length})` });
    for (const c of req) if (!r[col(c)]) issues.push({ row: rowNo, severity: 'error', message: `필수값 누락: ${c}` });
    for (const c of nums) {
      const v = r[col(c)];
      if (col(c) >= 0 && v && Number.isNaN(Number(v))) issues.push({ row: rowNo, severity: 'error', message: `숫자 아님: ${c}="${v}"` });
    }
    if (key && col(key) >= 0) {
      const k = r[col(key)];
      if (k && seen.has(k)) issues.push({ row: rowNo, severity: 'warn', message: `중복 키 ${k} (행 ${seen.get(k)})` });
      if (k) seen.set(k, rowNo);
    }
  });
  return {
    valid: !issues.some((x) => x.severity === 'error'),
    rows: rows.length,
    columns: header,
    errors: issues.filter((x) => x.severity === 'error').length,
    warnings: issues.filter((x) => x.severity === 'warn').length,
    issues,
  };
}

// Entity extractor: emails, URLs, phone numbers, dates, money amounts.
const PATTERNS = {
  email: /[\w.+-]+@[\w-]+\.[\w.-]+/g,
  url: /https?:\/\/[^\s)]+/g,
  phone: /(?:\+?\d{1,3}[-\s])?\(?\d{2,4}\)?[-\s]\d{3,4}[-\s]\d{4}/g,
  date: /\b\d{4}[-./]\d{1,2}[-./]\d{1,2}\b/g,
  money: /(?:[$€£₩]\s?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s?(?:USD|USDC|USDT|KRW|원|달러))/g,
};
function extractEntities({ text, types }) {
  if (!text) throw new Error('input.text is required');
  const want = types ? (Array.isArray(types) ? types : String(types).split(',')).map((t) => t.trim()) : Object.keys(PATTERNS);
  const out = {};
  for (const t of want) {
    if (!PATTERNS[t]) continue;
    out[t] = [...new Set(String(text).match(PATTERNS[t]) || [])];
  }
  return { entities: out, total: Object.values(out).reduce((a, v) => a + v.length, 0) };
}

const BUILTIN_AGENTS = [
  {
    id: 'summarizer', handler: summarize, name: '문서 요약 에이전트', provider: 'Market Labs', category: '텍스트',
    description: '회의록·보고서·메일 본문을 핵심 문장 위주로 추출 요약합니다 (한국어/영어).',
    price_usd: '0.05', fee_rate: 0.1,
    sample_input: { text: '이번 분기 신규 서비스는 3개 고객사를 대상으로 시범 운영되었다. A사는 결제 연동을 완료했고 B사는 데이터 이관이 지연되고 있다. 지연 원인은 레거시 파일의 메타데이터 누락이다. C사는 다음 달 착수 예정이다. 다음 분기에는 메타데이터 자동 추출 기능을 도입할 계획이다.', sentences: 2 },
  },
  {
    id: 'keywords', handler: keywords, name: '키워드 추출 에이전트', provider: 'Market Labs', category: '텍스트',
    description: '텍스트에서 빈도·불용어 기반 핵심 키워드를 추출합니다.',
    price_usd: '0.02', fee_rate: 0.1,
    sample_input: { text: '스테이블코인 결제는 소액 결제, 에이전트 간 거래, 국경 간 송금을 단순화한다. 스테이블코인 결제가 확산되면 결제 수수료가 줄어든다.', top: 5 },
  },
  {
    id: 'csv-validator', handler: csvValidate, name: 'CSV 데이터 검증 에이전트', provider: 'Market Labs', category: '데이터',
    description: 'CSV의 필수 컬럼·필수값 누락, 키 중복, 숫자 컬럼 형식, 컬럼 수 불일치를 검사합니다.',
    price_usd: '0.10', fee_rate: 0.1,
    sample_input: { csv: 'order_id,customer,amount,currency\nO-1001,Alice,120.50,USD\nO-1002,Bob,80,USD\nO-1001,Alice,120.50,USD\nO-1003,,45,USD\nO-1004,Carol,abc,USD', required: 'order_id,customer,amount', key: 'order_id', numeric: 'amount' },
  },
  {
    id: 'entity-extractor', handler: extractEntities, name: '개체 추출 에이전트', provider: 'Market Labs', category: '텍스트',
    description: '텍스트에서 이메일·URL·전화번호·날짜·금액을 추출합니다.',
    price_usd: '0.03', fee_rate: 0.1,
    sample_input: { text: '견적 문의는 sales@example.com 또는 02-1234-5678로 연락 주세요. 납기는 2026-12-15, 금액은 $1,250.00 입니다. 자세한 내용: https://example.com/quote' },
  },
];

module.exports = { BUILTIN_AGENTS };
