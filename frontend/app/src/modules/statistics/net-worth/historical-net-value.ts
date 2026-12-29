import { NumericString } from '@rotki/common';
import { z } from 'zod';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';

/** Each row replaces only the named balances. A zero closes the holding. */
export const HistoricalNetValue = z.object({
  debts: z.array(z.record(z.string(), NumericString)).optional(),
  liabilityAssets: z.array(z.string()),
  processingRequired: z.boolean(),
  processingStops: z.number().int().nonnegative(),
  stale: z.boolean(),
  times: z.array(z.number().nonnegative().multipleOf(SECONDS_PER_DAY)).default([]),
  values: z.array(z.record(z.string(), NumericString)).default([]),
}).refine(({ debts, times, values }) =>
  times.length === values.length
  && (!debts || debts.length === times.length)
  && times.every((day, i) => i === 0 || day > times[i - 1]));

export type HistoricalNetValue = z.infer<typeof HistoricalNetValue>;
