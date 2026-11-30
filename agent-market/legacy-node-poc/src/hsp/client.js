'use strict';
// HSP (HashKey Merchant) API client — spec: https://hashkey-merchant.github.io/
//  - HMAC-SHA256 request signing (X-App-Key / X-Signature / X-Timestamp / X-Nonce)
//  - ES256K JWT merchant_authorization over canonical cart contents
//  - One-time / reusable orders, payment queries, webhook verification
const crypto = require('crypto');
const { canonicalJSON, sha256Hex, hashCanonical, toMicros, fromMicros } = require('./canonical');
const { hmacHex, safeEqualHex, signEs256kJwt } = require('./crypto');

const API_PREFIX = '/api/v1';
const X402 = 'https://www.x402.org/';

const STATUS_FLOW = [
  'payment-required', 'payment-submitted', 'payment-verified', 'payment-processing',
  'payment-included', 'payment-safe', 'payment-finalized',
];
const TERMINAL = new Set(['payment-finalized', 'payment-failed']);

function statusRank(status) {
  return STATUS_FLOW.indexOf(status);
}

/** true when `status` has reached the required confirmation level (e.g. 'payment-safe'). */
function meetsConfirmation(status, level = 'payment-included') {
  if (!status || status === 'payment-failed') return false;
  return statusRank(status) >= statusRank(level);
}

class HspError extends Error {
  constructor(code, msg, httpStatus) {
    super(`HSP ${code}: ${msg}`);
    this.code = code;
    this.httpStatus = httpStatus;
  }
}

class HspClient {
  /**
   * @param {object} cfg
   *  baseUrl, appKey, appSecret, merchantPrivateKeyPem, merchantName, payTo,
   *  methods: [{network, chain_id, contract_address, coin}], mode
   */
  constructor(cfg) {
    this.cfg = cfg;
    this.log = cfg.log || (() => {});
  }

  get mode() { return this.cfg.mode; }

  signRequest(method, fullPath, query, bodyStr) {
    const ts = Math.floor(Date.now() / 1000).toString();
    const nonce = crypto.randomBytes(16).toString('hex');
    const bodyHash = bodyStr ? sha256Hex(bodyStr) : '';
    const message = [method.toUpperCase(), fullPath, query || '', bodyHash, ts, nonce].join('\n');
    return {
      'X-App-Key': this.cfg.appKey,
      'X-Timestamp': ts,
      'X-Nonce': nonce,
      'X-Signature': hmacHex(this.cfg.appSecret, message),
    };
  }

  async request(method, path, { query, body } = {}) {
    const fullPath = API_PREFIX + path;
    const qs = query ? new URLSearchParams(query).toString() : '';
    // Body is sent exactly as its canonical form so the body hash is unambiguous.
    const bodyStr = body !== undefined ? canonicalJSON(body) : '';
    const headers = { ...this.signRequest(method, fullPath, qs, bodyStr), Accept: 'application/json' };
    if (bodyStr) headers['Content-Type'] = 'application/json';
    const url = `${this.cfg.baseUrl.replace(/\/$/, '')}${fullPath}${qs ? `?${qs}` : ''}`;

    const t0 = Date.now();
    let res;
    try {
      res = await fetch(url, { method, headers, body: bodyStr || undefined, signal: AbortSignal.timeout(15000) });
    } catch (e) {
      this.log('hsp.request.error', { method, path, error: e.message });
      throw new HspError(-1, `network error: ${e.message}`, 0);
    }
    const text = await res.text();
    let json;
    try { json = JSON.parse(text); } catch { json = { code: res.status, msg: text.slice(0, 200) }; }
    this.log('hsp.request', { method, path: fullPath, query: qs, http: res.status, code: json.code, ms: Date.now() - t0 });
    if (!res.ok || json.code !== 0) throw new HspError(json.code ?? res.status, json.msg || 'error', res.status);
    return json.data;
  }

  /**
   * Build cart_mandate.contents.
   * items: [{label, amount}] merchandise; fees: [{label, amount}] added via x402 modifier.
   */
  buildCartContents({ cartId, paymentRequestId, items, fees = [], expiresInSec = 7200, userConfirm = true }) {
    const method_data = this.cfg.methods.map((m) => ({
      supported_methods: X402,
      data: {
        x402Version: 2,
        network: m.network,
        chain_id: m.chain_id,
        contract_address: m.contract_address,
        pay_to: this.cfg.payTo,
        coin: m.coin,
      },
    }));
    const usd = (v) => ({ currency: 'USD', value: fromMicros(toMicros(v)) });
    const itemsTotal = items.reduce((s, i) => s + toMicros(i.amount), 0n);
    const details = {
      id: paymentRequestId,
      display_items: items.map((i) => ({ label: i.label, amount: usd(i.amount) })),
      total: { label: 'Total', amount: { currency: 'USD', value: fromMicros(itemsTotal) } },
    };
    const feeItems = fees.filter((f) => toMicros(f.amount) > 0n);
    if (feeItems.length) {
      const feeTotal = feeItems.reduce((s, f) => s + toMicros(f.amount), 0n);
      details.modifiers = [{
        supported_methods: X402,
        additional_display_items: feeItems.map((f) => ({ label: f.label, amount: usd(f.amount) })),
        total: { label: 'Amount due', amount: { currency: 'USD', value: fromMicros(itemsTotal + feeTotal) } },
      }];
    }
    return {
      id: cartId,
      user_cart_confirmation_required: userConfirm,
      payment_request: { method_data, details },
      cart_expiry: new Date(Date.now() + expiresInSec * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z'),
      merchant_name: this.cfg.merchantName,
    };
  }

  signMerchantAuthorization(contents) {
    const now = Math.floor(Date.now() / 1000);
    return signEs256kJwt({
      iss: this.cfg.merchantName,
      sub: this.cfg.merchantName,
      aud: 'HashkeyMerchant',
      iat: now,
      exp: now + 3600,
      jti: `JWT-${now}-${crypto.randomBytes(6).toString('hex')}`,
      cart_hash: hashCanonical(contents),
    }, this.cfg.merchantPrivateKeyPem);
  }

  /** POST /merchant/orders (or /orders/reusable). Returns {payment_request_id, payment_url, multi_pay, contents}. */
  async createOrder({ contents, redirectUrl, reusable = false }) {
    const body = {
      cart_mandate: { contents, merchant_authorization: this.signMerchantAuthorization(contents) },
    };
    if (redirectUrl) body.redirect_url = redirectUrl;
    const data = await this.request('POST', reusable ? '/merchant/orders/reusable' : '/merchant/orders', { body });
    return { ...data, contents };
  }

  /** GET /merchant/payments with exactly one of cart_mandate_id | payment_request_id | flow_id. */
  async getPayment(filter) {
    const keys = Object.keys(filter).filter((k) => filter[k]);
    if (keys.length !== 1) throw new Error('getPayment needs exactly one filter');
    return this.request('GET', '/merchant/payments', { query: { [keys[0]]: filter[keys[0]] } });
  }

  async getReusablePayments(filter, page = 1, pageSize = 20) {
    return this.request('GET', '/merchant/payments/reusable', { query: { ...filter, page, page_size: pageSize } });
  }

  /** Verify webhook `X-Signature: t=<ts>,v1=<hex>` over `${t}.${rawBody}`. */
  verifyWebhook(rawBody, signatureHeader, toleranceSec = 300) {
    const parts = Object.fromEntries(String(signatureHeader || '').split(',').map((p) => {
      const i = p.indexOf('=');
      return [p.slice(0, i).trim(), p.slice(i + 1).trim()];
    }));
    const ts = Number(parts.t);
    if (!ts || !parts.v1) return { ok: false, reason: 'missing signature parts' };
    if (Math.abs(Math.floor(Date.now() / 1000) - ts) > toleranceSec) return { ok: false, reason: 'timestamp out of tolerance' };
    const expected = hmacHex(this.cfg.appSecret, `${ts}.${rawBody}`);
    return safeEqualHex(expected, parts.v1) ? { ok: true } : { ok: false, reason: 'signature mismatch' };
  }
}

module.exports = { HspClient, HspError, meetsConfirmation, statusRank, STATUS_FLOW, TERMINAL, X402 };
