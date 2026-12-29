import { z } from 'zod';
import { AssetEntry } from '../balances';
import { type BigNumber, NumericString } from '../numbers';

const TimedEntry = z.object({ time: z.number().positive() });

const AssetDistribution = z.object({
  ...TimedEntry.shape,
  usdValue: NumericString,
});

/**
 * A row of `/statistics/balance`, which serializes a `SingleDBAssetBalance` (a timed_balances row)
 * rather than a `Balance`, so it sends `usd_value` and no `value`. This was built on the shared
 * `Balance` schema until 1.44: zod dropped the undeclared `usdValue` and `value` fell back to its
 * default of zero, so every point parsed as zero-valued. See #12822.
 *
 * Liability rows carry a negative `amount` and `usdValue`, so debt plots below the zero axis.
 */
const TimedBalance = z.object({
  amount: NumericString,
  category: z.enum(['asset', 'liability']).optional(),
  ...AssetDistribution.shape,
});

export type TimedBalance = z.infer<typeof TimedBalance>;

export const TimedBalances = z.array(TimedBalance);

export type TimedBalances = z.infer<typeof TimedBalances>;

export const OwnedAssets = z.array(z.string());

export type OwnedAssets = z.infer<typeof OwnedAssets>;

const LocationDataItem = z.object({
  location: z.string().min(1),
  ...AssetDistribution.shape,
});

export const LocationData = z.array(LocationDataItem);

export type LocationData = z.infer<typeof LocationData>;

const TimedAssetBalance = z.object({
  ...AssetEntry.shape,
  ...AssetDistribution.shape,
});

export const TimedAssetBalances = z.array(TimedAssetBalance);

export type TimedAssetBalances = z.infer<typeof TimedAssetBalances>;

export const NetValue = z.object({
  data: z.array(NumericString),
  times: z.array(z.number()),
});

export type NetValue = z.infer<typeof NetValue>;

export const TimedAssetHistoricalBalances = z.object({
  lastGroupIdentifier: z.tuple([z.number(), z.string()]).optional(),
  times: z.array(z.number().positive()),
  values: z.array(NumericString),
});

export type TimedAssetHistoricalBalances = z.infer<typeof TimedAssetHistoricalBalances>;

export const HistoricalAssetPricePayload = z.object({
  asset: z.string(),
  excludeTimestamps: z.array(z.number()).optional(),
  fromTimestamp: z.number(),
  interval: z.number(),
  onlyCachePeriod: z.number().optional(),
  sameDay: z.boolean().optional(),
  toTimestamp: z.number(),
});

export type HistoricalAssetPricePayload = z.infer<typeof HistoricalAssetPricePayload>;

/**
 * The days a historical price query did not price, by why.
 *
 * @remarks
 * Only `noPricesTimestamps` means the oracles have no price. Rate-limited days and the days an
 * oracle could not be reached (`failedPricesTimestamps`) are worth asking again later. The latter
 * defaults to empty for a backend that predates it.
 */
export const FailedHistoricalAssetPriceResponse = z.object({
  failedPricesTimestamps: z.array(z.number()).default([]),
  noPricesTimestamps: z.array(z.number()),
  rateLimitedPricesTimestamps: z.array(z.number()),
});

export type FailedHistoricalAssetPriceResponse = z.infer<typeof FailedHistoricalAssetPriceResponse>;

export const HistoricalAssetPriceResponse = FailedHistoricalAssetPriceResponse.extend({
  prices: z.record(z.string(), NumericString),
});

export type HistoricalAssetPriceResponse = z.infer<typeof HistoricalAssetPriceResponse>;

export const CommonQueryStatusData = z.object({
  processed: z.number(),
  total: z.number(),
});

export type CommonQueryStatusData = z.infer<typeof CommonQueryStatusData>;

/**
 * Where a resolved historic price came from, best first.
 *
 * @remarks
 * Only `exact` is a real price for that time. The rest are stand-ins a chart must flag, and
 * `missing` means no price at all: the value is left out, never counted as zero.
 */
export const PriceQuality = {
  EXACT: 'exact',
  CARRIED: 'carried',
  BACK_FILLED: 'back-filled',
  CURRENT: 'current',
  MISSING: 'missing',
} as const;

export type PriceQuality = typeof PriceQuality[keyof typeof PriceQuality];

/** A historic price in the main currency, with where it came from. */
export interface ResolvedPrice {
  /** Undefined only when `quality` is missing. */
  readonly price: BigNumber | undefined;
  readonly quality: PriceQuality;
  /** When the price used was quoted, unix seconds; absent for today's price and a missing one. */
  readonly time?: number;
}
