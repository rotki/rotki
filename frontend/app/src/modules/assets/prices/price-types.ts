import type { PaginationRequestPayload } from '@/modules/core/common/common-types';
import { AssetEntry, type Balance, type BigNumber, NumericString } from '@rotki/common';
import { forEach } from 'es-toolkit/compat';
import { z } from 'zod';
import { CollectionCommonFields } from '@/modules/core/common/collection';
import { PriceOracle, PriceOracleEnum } from '@/modules/settings/types/price-oracle';

/** A settled zero for an asset that only has a price when the user sets one. */
export const DEFAULT_PRICE_SOURCE = 'default';

const AssetPriceInput = z.tuple([NumericString, z.number()]);

export const AssetPrice = z.object({
  isManualPrice: z.boolean(),
  oracle: z.string(),
  /**
   * Whether no oracle could price this asset, so it renders as unknown rather than as $0.
   *
   * @remarks
   * The backend reports an unpriceable asset as a zero price attributed to the blockchain oracle,
   * which is indistinguishable from a genuine zero until those two are read together.
   */
  priceMissing: z.boolean().optional(),
  usdPrice: NumericString.nullish(),
  value: NumericString,
});

export type AssetPrice = z.infer<typeof AssetPrice>;

export const AssetPrices = z.record(z.string(), AssetPrice);

export type AssetPrices = z.infer<typeof AssetPrices>;

export const AssetPriceResponse = z.object({
  assets: z.record(z.string(), AssetPriceInput),
  oracles: z.partialRecord(PriceOracleEnum.or(z.literal(DEFAULT_PRICE_SOURCE)), z.number()),
  targetAsset: z.string(),
}).transform((response) => {
  const mappedAssets: AssetPrices = {};
  const assets = response.assets;

  forEach(assets, (val, asset) => {
    const [value, oracle] = val;
    const oracleKey = Object.entries(response.oracles).find(([_, value]) => value === oracle)?.[0] ?? '';

    mappedAssets[asset] = {
      isManualPrice: oracle === response.oracles[PriceOracle.MANUALCURRENT],
      oracle: oracleKey,
      priceMissing: value.isZero() && oracleKey === PriceOracle.BLOCKCHAIN,
      value,
    };
  });

  return mappedAssets;
});

export type AssetPriceResponse = z.infer<typeof AssetPriceResponse>;

const AssetPair = z.object({
  fromAsset: z.string(),
  toAsset: z.string(),
});

type AssetPair = z.infer<typeof AssetPair>;

export interface OracleCachePayload extends AssetPair {
  readonly source: PriceOracle;
  readonly purgeOld: boolean;
}

export interface OracleCacheMeta extends AssetPair {
  readonly fromTimestamp: string;
  readonly toTimestamp: string;
}

const TimedPrices = z.record(z.string(), NumericString);
const AssetTimedPrices = z.record(z.string(), TimedPrices);

export const HistoricPrices = z.object({
  assets: AssetTimedPrices,
  targetAsset: z.string(),
});

export type HistoricPrices = z.infer<typeof HistoricPrices>;

export interface HistoricPricePayload extends AssetPair {
  readonly timestamp: number;
}

export interface HistoricPricesPayload {
  readonly assetsTimestamp: string[][];
  readonly targetAsset: string;
  readonly onlyCachePeriod?: number;
}

export interface AssetPriceInfo extends Balance {
  readonly price: BigNumber;
}

export const ManualPrice = z.object({
  ...AssetPair.shape,
  price: NumericString,
});

export type ManualPrice = z.infer<typeof ManualPrice>;

export type ManualPriceWithUsd = ManualPrice & {
  id: number;
  usdPrice: BigNumber;
};

export const ManualPrices = z.array(ManualPrice);

export type ManualPrices = z.infer<typeof ManualPrices>;

export const HistoricalPrice = z.object({
  ...ManualPrice.shape,
  timestamp: z.number(),
});

export type HistoricalPrice = z.infer<typeof HistoricalPrice>;

export const HistoricalPrices = z.array(HistoricalPrice);

export type HistoricalPrices = z.infer<typeof HistoricalPrices>;

export const ManualPriceFormPayload = z.object({
  ...AssetPair.shape,
  price: z.string(),
});

export type ManualPriceFormPayload = z.infer<typeof ManualPriceFormPayload>;

export const HistoricalPriceFormPayload = z.object({
  ...ManualPriceFormPayload.shape,
  sourceType: z.string(),
  timestamp: z.number(),
});

export type HistoricalPriceFormPayload = z.infer<typeof HistoricalPriceFormPayload>;

export const HistoricalPriceDeletePayload = z.object({
  ...AssetPair.shape,
  sourceType: z.string(),
  timestamp: z.number(),
});

export type HistoricalPriceDeletePayload = z.infer<typeof HistoricalPriceDeletePayload>;

export interface ManualPricePayload {
  readonly fromAsset: string | null;
  readonly toAsset: string | null;
}

export const PriceInformation = z.object({
  manuallyInput: z.boolean(),
  priceAsset: z.string().min(1),
  priceInAsset: NumericString,
  price: NumericString,
});

export type PriceInformation = z.infer<typeof PriceInformation>;

const NftPrice = z.object({
  ...PriceInformation.shape,
  ...AssetEntry.shape,
});

export const NftPriceArray = z.array(NftPrice);

export type NftPriceArray = z.infer<typeof NftPriceArray>;

export const OraclePriceEntry = z.object({
  fromAsset: z.string(),
  price: NumericString,
  sourceType: z.string(),
  timestamp: z.number(),
  toAsset: z.string(),
});

export type OraclePriceEntry = z.infer<typeof OraclePriceEntry>;

const OraclePriceEntries = z.array(OraclePriceEntry);

type OraclePriceEntries = z.infer<typeof OraclePriceEntries>;

export const OraclePricesCollectionResponse = CollectionCommonFields.extend({
  entries: OraclePriceEntries,
});

export type OraclePricesCollectionResponse = z.infer<typeof OraclePricesCollectionResponse>;

export interface OraclePricesQuery extends PaginationRequestPayload<OraclePriceEntry> {
  readonly fromAsset?: string;
  readonly fromTimestamp?: number;
  readonly sourceType?: string;
  readonly toAsset?: string;
  readonly toTimestamp?: number;
}

/**
 * Whether an oracle ever recorded a price, per requested asset identifier.
 *
 * @remarks
 * `true` means an oracle priced the asset before, so a current zero is a genuine missing price
 * rather than an asset the oracles never supported.
 */
export const AssetOraclePriceExistence = z.record(z.string(), z.boolean());

export type AssetOraclePriceExistence = z.infer<typeof AssetOraclePriceExistence>;
