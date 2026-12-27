import { makePayment, makePaymentPreview } from '@test/fixtures/annual-close';
import { describe, expect, it } from 'vitest';
import { reviewPayments } from './payment-review';

describe('reviewPayments', () => {
  const saved = makePayment();

  it.each([
    { field: 'address whitespace', row: makePayment({ address: ` ${saved.address}` }) },
    { field: 'reference whitespace', row: makePayment({ ref: `${saved.ref} ` }) },
    { field: 'timestamp', row: makePayment({ timestamp: saved.timestamp + 1 }) },
    { field: 'asset', row: makePayment({ asset: 'legacy_btc' }) },
  ])('should flag changed payment $field even if the transaction is unchanged', ({ row }) => {
    const review = reviewPayments(makePaymentPreview(row).payments, [saved], new Set());
    expect(review.rows[0]).toMatchObject({ conflict: saved, status: 'conflict' });
    expect(review.counts.included).toBe(0);
    expect(review.counts.exact).toBe(0);
  });
});
