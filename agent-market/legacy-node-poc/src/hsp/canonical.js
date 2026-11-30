'use strict';
// Canonical JSON (RFC 8785 style, as required by HSP docs):
// keys sorted recursively, arrays keep order, compact output.
const crypto = require('crypto');

function sortKeys(val) {
  if (val === null || typeof val !== 'object') return val;
  if (Array.isArray(val)) return val.map(sortKeys);
  const out = {};
  for (const k of Object.keys(val).sort()) {
    if (val[k] !== undefined) out[k] = sortKeys(val[k]);
  }
  return out;
}

function canonicalJSON(obj) {
  return JSON.stringify(sortKeys(obj));
}

function sha256Hex(input) {
  return crypto.createHash('sha256').update(input, 'utf8').digest('hex');
}

function hashCanonical(obj) {
  return sha256Hex(canonicalJSON(obj));
}

// ---- decimal helpers (USD / token amounts as strings, 6-decimal precision) ----
const SCALE = 1_000_000n;

function toMicros(value) {
  const s = String(value).trim();
  if (!/^-?\d+(\.\d+)?$/.test(s)) throw new Error(`invalid decimal: ${value}`);
  const neg = s.startsWith('-');
  const [i, f = ''] = s.replace('-', '').split('.');
  const frac = (f + '000000').slice(0, 6);
  const v = BigInt(i) * SCALE + BigInt(frac);
  return neg ? -v : v;
}

function fromMicros(m) {
  const v = BigInt(m);
  const neg = v < 0n;
  const a = neg ? -v : v;
  let frac = (a % SCALE).toString().padStart(6, '0').replace(/0+$/, '');
  if (frac.length < 2) frac = frac.padEnd(2, '0');
  return `${neg ? '-' : ''}${a / SCALE}.${frac}`;
}

module.exports = { sortKeys, canonicalJSON, sha256Hex, hashCanonical, toMicros, fromMicros };
