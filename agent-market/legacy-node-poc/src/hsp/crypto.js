'use strict';
// HMAC-SHA256 request signing + ES256K (secp256k1) JWT for HSP merchant_authorization.
const crypto = require('crypto');

const SECP256K1_N = BigInt('0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141');
const HALF_N = SECP256K1_N >> 1n;

const b64url = (buf) => Buffer.from(buf).toString('base64url');
const fromB64url = (s) => Buffer.from(s, 'base64url');

function hmacHex(secret, message) {
  return crypto.createHmac('sha256', secret).update(message, 'utf8').digest('hex');
}

function safeEqualHex(a, b) {
  const ba = Buffer.from(String(a || ''), 'utf8');
  const bb = Buffer.from(String(b || ''), 'utf8');
  return ba.length === bb.length && crypto.timingSafeEqual(ba, bb);
}

// Normalize ECDSA signature to low-S (r||s, 64 bytes) for maximum verifier compatibility.
function toLowS(sig) {
  const r = sig.subarray(0, 32);
  let s = BigInt('0x' + sig.subarray(32).toString('hex'));
  if (s > HALF_N) s = SECP256K1_N - s;
  return Buffer.concat([r, Buffer.from(s.toString(16).padStart(64, '0'), 'hex')]);
}

function signEs256kJwt(claims, privateKeyPem) {
  const header = { alg: 'ES256K', typ: 'JWT' };
  const input = `${b64url(JSON.stringify(header))}.${b64url(JSON.stringify(claims))}`;
  const raw = crypto.sign('sha256', Buffer.from(input), { key: privateKeyPem, dsaEncoding: 'ieee-p1363' });
  return `${input}.${b64url(toLowS(raw))}`;
}

function verifyEs256kJwt(token, publicKeyPem) {
  const parts = String(token || '').split('.');
  if (parts.length !== 3) throw new Error('malformed JWT');
  const header = JSON.parse(fromB64url(parts[0]).toString());
  if (header.alg !== 'ES256K') throw new Error('JWT alg must be ES256K');
  const ok = crypto.verify(
    'sha256',
    Buffer.from(`${parts[0]}.${parts[1]}`),
    { key: publicKeyPem, dsaEncoding: 'ieee-p1363' },
    fromB64url(parts[2])
  );
  if (!ok) throw new Error('JWT signature invalid');
  return { header, payload: JSON.parse(fromB64url(parts[1]).toString()) };
}

function generateMerchantKeyPair() {
  const { privateKey, publicKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'secp256k1' });
  return {
    privateKeyPem: privateKey.export({ type: 'pkcs8', format: 'pem' }),
    publicKeyPem: publicKey.export({ type: 'spki', format: 'pem' }),
  };
}

function publicKeyFromPrivate(privateKeyPem) {
  return crypto.createPublicKey(privateKeyPem).export({ type: 'spki', format: 'pem' });
}

module.exports = {
  hmacHex, safeEqualHex, signEs256kJwt, verifyEs256kJwt,
  generateMerchantKeyPair, publicKeyFromPrivate, b64url,
};
