import { describe, expect, it } from 'vitest';
import { parsePaymentReference } from './payment-reference';

const evm = `0x${'ab'.repeat(32)}`;
const bitcoin = 'c3'.repeat(32);
const solana = `${'9'.repeat(86)}a`;

describe('annual payment references', () => {
  it.each([
    ['arbiscan.io/tx', 'arbitrum one', evm],
    ['basescan.org/tx', 'base', evm],
    ['bscscan.com/tx', 'binance sc', evm],
    ['etherscan.io/tx', 'ethereum', evm],
    ['gnosisscan.io/tx', 'gnosis', evm],
    ['hyperevmscan.io/tx', 'hyperliquid', evm],
    ['explorer.inkonchain.com/tx', 'ink', evm],
    ['monadscan.com/tx', 'monad', evm],
    ['optimistic.etherscan.io/tx', 'optimism', evm],
    ['polygonscan.com/tx', 'polygon pos', evm],
    ['robinhoodchain.blockscout.com/tx', 'robinhood', evm],
    ['scrollscan.com/tx', 'scroll', evm],
    ['sonicscan.org/tx', 'sonic', evm],
    ['zkscan.io/explorer/transactions', 'zksync lite', evm],
    ['mempool.space/tx', 'bitcoin', bitcoin],
    ['blockstream.info/tx', 'bitcoin', bitcoin],
    ['blockchain.com/explorer/transactions/btc', 'bitcoin', bitcoin],
    ['blockchain.com/explorer/transactions/bch', 'bitcoin cash', bitcoin],
    ['solscan.io/tx', 'solana', solana],
  ])('should recognize %s and explicit %s references and retain only the canonical transaction', (path, location, hash) => {
    const expected = `${location}:${hash}`;
    const original = hash === solana ? hash : hash.toUpperCase();
    expect(parsePaymentReference(`HTTPS://WWW.${path.toUpperCase()}/${original}/?invoice=sample#private`)).toBe(expected);
    expect(parsePaymentReference(`http://${path}/${hash}#sample`)).toBe(expected);
    expect(parsePaymentReference(`${path}/${hash}`)).toBe(expected);
    expect(parsePaymentReference(` ${location.toUpperCase().replaceAll(' ', '_')} : ${original} `)).toBe(expected);
    expect(parsePaymentReference(expected)).toBe(expected);
  });

  it('should accept leading zero bytes in a Solana signature and reject invalid base58 or byte lengths', () => {
    const zero = '1'.repeat(64);
    expect(parsePaymentReference(`solana:${zero}`)).toBe(`solana:${zero}`);
    for (const hash of ['1'.repeat(63), '1'.repeat(65), '2'.repeat(87), 'z'.repeat(88), '0'.repeat(88), 'A'.repeat(89)])
      expect(parsePaymentReference(`solana:${hash}`)).toBe('invalid');
  });

  it('should mark suspicious links, unsupported prefixes, bare hashes and malformed transactions invalid', () => {
    const invalid = [
      `https://etherscan.io.invalid/tx/${evm}`,
      `https://etherscan.io@other.invalid/tx/${evm}`,
      `https://customer@etherscan.io/tx/${evm}`,
      `https://etherscan.io:443/tx/${evm}`,
      `https://etherscan.io/private/../tx/${evm}`,
      `https://etherscan.io/tx/${evm}/private`,
      `https://etherscan.io/tx/${evm}//`,
      `https://etherscan.io/address/${evm}`,
      `https://mempool.space/testnet/tx/${bitcoin}`,
      `https://avascan.info/blockchain/c/tx/${evm}`,
      `https://sochain.com/doge/tx/${bitcoin}`,
      `https://unsupported.invalid/?redirect=https://etherscan.io/tx/${evm}`,
      `https://zKscan.io/explorer/transactions/${evm}`,
      `ftp://etherscan.io/tx/${evm}`,
      `ethereum:${evm}?customer=sample`,
      `bitcoin:${evm}`,
      `ethereum:${bitcoin}`,
      `subscription:${evm}`,
      `eth:${evm}`,
      `btc:${bitcoin}`,
      'https://www.etherscan.io/private',
      'unknown.invalid/transaction?customer',
      'bitcoin:not-a-hash',
      '0xnot-a-hash',
      'https://etherscan.io/tx/0xabcd',
      'solana:',
      bitcoin,
      evm,
    ];
    expect(invalid.map(parsePaymentReference)).toEqual(invalid.map(() => 'invalid'));
  });

  it('should skip empty values and unrelated identifiers without treating them as failed transactions', () => {
    const skipped = ['', '  ', 'subscription-987', 'provider:unrelated', 'order0x9', 'https://example.invalid/order/123'];
    expect(skipped.map(parsePaymentReference)).toEqual(skipped.map(() => 'skipped'));
  });
});
