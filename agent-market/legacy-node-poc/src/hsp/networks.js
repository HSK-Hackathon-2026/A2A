'use strict';
// Supported chain/token table from HSP docs (onboarding.md, v2.3.0).
const TESTNET = [
  { network: 'hashkey-testnet', chain_id: 133, coin: 'USDC', contract_address: '0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6', decimals: 6, protocol: 'eip3009' },
  { network: 'hashkey-testnet', chain_id: 133, coin: 'USDT', contract_address: '0x372325443233fEbaC1F6998aC750276468c83CC6', decimals: 6, protocol: 'permit2' },
  { network: 'sepolia', chain_id: 11155111, coin: 'USDC', contract_address: '0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238', decimals: 6, protocol: 'eip3009' },
  { network: 'sepolia', chain_id: 11155111, coin: 'USDT', contract_address: '0xff5588b3b38dff1b4b49bfdcbf985e84d8751a0e', decimals: 6, protocol: 'permit2' },
  { network: 'base-sepolia', chain_id: 84532, coin: 'USDC', contract_address: '0x036CbD53842c5426634e7929541eC2318f3dCF7e', decimals: 6, protocol: 'eip3009' },
  { network: 'arbitrum-sepolia', chain_id: 421614, coin: 'USDC', contract_address: '0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d', decimals: 6, protocol: 'eip3009' },
  { network: 'arbitrum-sepolia', chain_id: 421614, coin: 'USDT', contract_address: '0xc52f0FD29292393D253420205BF1dDCc5a0ED224', decimals: 6, protocol: 'permit2' },
  { network: 'bsc-testnet', chain_id: 97, coin: 'USDT', contract_address: '0xBDec532A2675D3a6a091624b1FE878Ff58a43997', decimals: 18, protocol: 'permit2' },
];

const MAINNET = [
  { network: 'hashkey', chain_id: 177, coin: 'USDC', contract_address: '0x054ed45810DbBAb8B27668922D110669c9D88D0a', decimals: 6, protocol: 'eip3009' },
  { network: 'hashkey', chain_id: 177, coin: 'USDT', contract_address: '0xf1b50ed67a9e2cc94ad3c477779e2d4cbfff9029', decimals: 6, protocol: 'permit2' },
  { network: 'ethereum', chain_id: 1, coin: 'USDC', contract_address: '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', decimals: 6, protocol: 'eip3009' },
  { network: 'ethereum', chain_id: 1, coin: 'USDT', contract_address: '0xdac17f958d2ee523a2206206994597c13d831ec7', decimals: 6, protocol: 'permit2' },
  { network: 'base', chain_id: 8453, coin: 'USDC', contract_address: '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913', decimals: 6, protocol: 'eip3009' },
  { network: 'arbitrum', chain_id: 42161, coin: 'USDC', contract_address: '0xaf88d065e77c8cC2239327C5EDb3A432268e5831', decimals: 6, protocol: 'eip3009' },
  { network: 'arbitrum', chain_id: 42161, coin: 'USDT', contract_address: '0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9', decimals: 6, protocol: 'permit2' },
  { network: 'bsc', chain_id: 56, coin: 'USDT', contract_address: '0x55d398326f99059fF775485246999027B3197955', decimals: 18, protocol: 'permit2' },
];

const ALL = [...TESTNET, ...MAINNET];

function findToken(network, coin) {
  return ALL.find((t) => t.network === network && t.coin.toUpperCase() === String(coin).toUpperCase());
}

// "hashkey-testnet:USDC,hashkey-testnet:USDT" -> token rows
function parseMethodList(spec) {
  return String(spec || 'hashkey-testnet:USDC')
    .split(',').map((s) => s.trim()).filter(Boolean)
    .map((pair) => {
      const [network, coin] = pair.split(':');
      const t = findToken(network, coin);
      if (!t) throw new Error(`Unsupported HSP network/token: ${pair}`);
      return t;
    });
}

module.exports = { TESTNET, MAINNET, ALL, findToken, parseMethodList };
