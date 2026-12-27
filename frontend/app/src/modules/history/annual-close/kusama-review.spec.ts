import { makeKusamaExtrinsic } from '@test/fixtures/annual-close';
import { describe, expect, it } from 'vitest';
import { kusamaKey } from './annual-imports';
import { reviewKusama } from './kusama-review';

describe('reviewKusama', () => {
  const saved = makeKusamaExtrinsic({ kind: 'fee' });

  it.each([
    { field: 'extrinsic index', row: makeKusamaExtrinsic({ extrinsicIndex: '120-8' }) },
    { field: 'hash', row: makeKusamaExtrinsic({ reference: `0x${'b'.repeat(64)}` }) },
    { field: 'timestamp', row: makeKusamaExtrinsic({ timestamp: saved.timestamp + 1 }) },
    { field: 'account', row: makeKusamaExtrinsic({ address: 'Another fictional account' }) },
    { field: 'receipt kind', row: makeKusamaExtrinsic({ kind: 'receipt' }) },
  ])('should flag a conflicting $field across legs of a previously included extrinsic', ({ row }) => {
    const key = kusamaKey(row);
    const review = reviewKusama(new Map([[key, row]]), [saved]);
    expect(review.conflicts.get(key)).toStrictEqual(saved);
    expect(review.locked.size).toBe(0);
    expect(review.selectable.size).toBe(0);
  });

  it('should allow a distinct leg at the same index to have its own amount', () => {
    const send = makeKusamaExtrinsic({ amount: '2' });
    const key = kusamaKey(send);
    const review = reviewKusama(new Map([[key, send]]), [saved]);
    expect(review.selectable.has(key)).toBe(true);
    expect(review.conflicts.size).toBe(0);
  });
});
