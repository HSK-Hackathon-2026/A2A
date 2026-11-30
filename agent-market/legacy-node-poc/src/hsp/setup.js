'use strict';
// Wires the HSP client for either `sandbox` (local gateway with identical API) or `live` (HashKey QA/Prod).
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { HspClient } = require('./client');
const { parseMethodList } = require('./networks');
const { generateMerchantKeyPair, publicKeyFromPrivate } = require('./crypto');
const { createSandboxGateway } = require('./sandbox-gateway');

const SANDBOX_MOUNT = '/hsp-sandbox';

function setupHsp({ app, dataDir, port, merchantName, log = () => {} }) {
  const mode = (process.env.HSP_MODE || 'sandbox').toLowerCase();
  const publicBaseUrl = (process.env.PUBLIC_BASE_URL || `http://localhost:${port}`).replace(/\/$/, '');
  const methods = parseMethodList(process.env.HSP_METHODS || 'hashkey-testnet:USDC');
  merchantName = process.env.HSP_MERCHANT_NAME || merchantName;

  let cfg;
  if (mode === 'live') {
    const keyPath = process.env.HSP_MERCHANT_PRIVATE_KEY_PATH;
    const missing = ['HSP_APP_KEY', 'HSP_APP_SECRET', 'HSP_MERCHANT_PRIVATE_KEY_PATH', 'HSP_PAY_TO']
      .filter((k) => !process.env[k]);
    if (missing.length) throw new Error(`HSP_MODE=live requires env: ${missing.join(', ')}`);
    cfg = {
      mode,
      baseUrl: process.env.HSP_BASE_URL || 'https://merchant-qa.hashkeymerchant.com',
      appKey: process.env.HSP_APP_KEY,
      appSecret: process.env.HSP_APP_SECRET,
      merchantPrivateKeyPem: fs.readFileSync(path.resolve(keyPath), 'utf8'),
      merchantName,
      payTo: process.env.HSP_PAY_TO,
      methods,
      log,
    };
  } else {
    fs.mkdirSync(dataDir, { recursive: true });
    const credFile = path.join(dataDir, 'hsp-sandbox-credentials.json');
    let cred;
    if (fs.existsSync(credFile)) {
      cred = JSON.parse(fs.readFileSync(credFile, 'utf8'));
    } else {
      const kp = generateMerchantKeyPair();
      cred = {
        appKey: `ak_sbx_${crypto.randomBytes(6).toString('hex')}`,
        appSecret: crypto.randomBytes(32).toString('hex'),
        merchantPrivateKeyPem: kp.privateKeyPem,
        payTo: `0x${crypto.randomBytes(20).toString('hex')}`,
      };
      fs.writeFileSync(credFile, JSON.stringify(cred, null, 2), { mode: 0o600 });
    }
    cfg = {
      mode: 'sandbox',
      baseUrl: `http://localhost:${port}${SANDBOX_MOUNT}`,
      appKey: cred.appKey,
      appSecret: cred.appSecret,
      merchantPrivateKeyPem: cred.merchantPrivateKeyPem,
      merchantName,
      payTo: process.env.HSP_PAY_TO || cred.payTo,
      methods,
      log,
    };
    const gateway = createSandboxGateway({
      dataDir,
      publicBaseUrl: publicBaseUrl + SANDBOX_MOUNT,
      speed: Number(process.env.HSP_SANDBOX_SPEED || 1),
      apps: [{
        appKey: cfg.appKey,
        appSecret: cfg.appSecret,
        publicKeyPem: publicKeyFromPrivate(cfg.merchantPrivateKeyPem),
        webhookUrl: `http://localhost:${port}/webhooks/hsp`,
      }],
    });
    app.use(SANDBOX_MOUNT, gateway.router);
  }

  const client = new HspClient(cfg);
  const info = {
    mode: cfg.mode,
    baseUrl: cfg.baseUrl,
    merchantName: cfg.merchantName,
    payTo: cfg.payTo,
    methods: cfg.methods.map((m) => `${m.network}:${m.coin}`),
    appKey: cfg.appKey.replace(/^(.{6}).*(.{4})$/, '$1…$2'),
    sandboxAutoPayUrl: cfg.mode === 'sandbox' ? `${publicBaseUrl}${SANDBOX_MOUNT}/flow` : null,
  };
  return { client, info, publicBaseUrl };
}

module.exports = { setupHsp, SANDBOX_MOUNT };
