import { Blockchain, isValidBtcTxHash, isValidEvmTxHash } from '@rotki/common';
import { base58 } from '@scure/base';
import { explorerUrls } from '@/modules/assets/asset-urls';

type PaymentReference = `${string}:${string}` | 'invalid' | 'skipped';

/** Annual payments accept only the transaction locations in accounting/annual/payments.py. */
const paymentChains = new Map<string, Blockchain>([
  ['arbitrum one', Blockchain.ARBITRUM_ONE],
  ['base', Blockchain.BASE],
  ['binance sc', Blockchain.BSC],
  ['bitcoin', Blockchain.BTC],
  ['bitcoin cash', Blockchain.BCH],
  ['ethereum', Blockchain.ETH],
  ['gnosis', Blockchain.GNOSIS],
  ['hyperliquid', Blockchain.HYPERLIQUID],
  ['ink', Blockchain.INK],
  ['monad', Blockchain.MONAD],
  ['optimism', Blockchain.OPTIMISM],
  ['polygon pos', Blockchain.POLYGON_POS],
  ['robinhood', Blockchain.ROBINHOOD],
  ['scroll', Blockchain.SCROLL],
  ['solana', Blockchain.SOLANA],
  ['sonic', Blockchain.SONIC],
  ['zksync lite', Blockchain.ZKSYNC_LITE],
]);

/** Compare the literal path. URL normalization would silently discard credentials or dot segments. */
function explorerPath(value: string): string {
  const end = value.search(/[?#]/);
  const path = end === -1 ? value : value.slice(0, end);
  return path.replace(/^https?:\/\//i, '').replace(/^www\./i, '').replace(/\/$/, '');
}

function explorerHost(path: string): string {
  const slash = path.indexOf('/');
  return (slash === -1 ? path : path.slice(0, slash)).toLowerCase();
}

const explorers = new Map<string, string>([
  ['blockstream.info/tx', 'bitcoin'],
  ['blockchain.com/explorer/transactions/btc', 'bitcoin'],
]);
for (const [location, chain] of paymentChains) {
  const transaction = explorerUrls[chain].transaction;
  if (transaction)
    explorers.set(explorerPath(transaction), location);
}

const explorerHosts = new Set(Array.from(explorers.keys(), explorerHost));
const transactionLike = /(?:^|[ \t\n\r\f\v:/])0x|[\da-f]{64}|\/(?:tx|transactions?)(?:[/?#]|$)/i;

/** Leading zero bytes can give a valid 64-byte signature fewer than 87 base58 characters. */
function validSignature(hash: string): boolean {
  if (hash.length < 64 || hash.length > 88)
    return false;
  try {
    return base58.decode(hash).length === 64;
  }
  catch {
    return false;
  }
}

function transactionReference(location: string, hash: string): PaymentReference {
  const chain = paymentChains.get(location);
  if (!chain)
    return 'invalid';
  if (chain === Blockchain.SOLANA)
    return validSignature(hash) ? `${location}:${hash}` : 'invalid';

  const normalized = hash.toLowerCase();
  const valid = chain === Blockchain.BTC || chain === Blockchain.BCH
    ? isValidBtcTxHash(normalized)
    : isValidEvmTxHash(normalized);
  return valid ? `${location}:${normalized}` : 'invalid';
}

/** Rebuild the reference from a trusted location and a complete, chain-specific transaction ID. */
export function parsePaymentReference(input: string): PaymentReference {
  const value = input.trim();
  const colon = value.indexOf(':');
  if (colon !== -1) {
    const location = value.slice(0, colon).trim().toLowerCase().replaceAll('_', ' ');
    if (paymentChains.has(location))
      return transactionReference(location, value.slice(colon + 1).trim());
  }

  const path = explorerPath(value);
  const slash = path.lastIndexOf('/');
  if (slash > 0) {
    const prefix = path.slice(0, slash);
    const location = /^[!-~]+$/.test(prefix) && explorers.get(prefix.toLowerCase());
    if (location)
      return transactionReference(location, path.slice(slash + 1));
  }

  return explorerHosts.has(explorerHost(path)) || transactionLike.test(value) ? 'invalid' : 'skipped';
}
