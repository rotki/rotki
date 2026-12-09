import type { AssetBalances } from '@/modules/balances/types/balances';
import type { PaginationRequestPayload } from '@/modules/core/common/common-types';
import { AssetBalance, type BigNumber, NumericString } from '@rotki/common';
import { z } from 'zod';
import { type Collection, CollectionCommonFields } from '@/modules/core/common/collection';
import { ExchangeRegion } from '@/modules/core/common/location';

export const KrakenAccountType = z.enum(['starter', 'intermediate', 'pro']);

export type KrakenAccountType = z.infer<typeof KrakenAccountType>;

/** Which exchange connection to pull the history of. */
export const QueryExchangeEventsPayload = z.object({
  identifier: z.string(),
});

export type QueryExchangeEventsPayload = z.infer<typeof QueryExchangeEventsPayload>;

/** An exchange connector and what setting up an API key for it needs. */
export const ExchangeConnector = z.object({
  connector: z.string(),
  location: z.string(),
  isExchangeWithPassphrase: z.boolean(),
  isExchangeWithoutApiSecret: z.boolean(),
  experimental: z.boolean(),
  // The exchange's own regions, the default one first.
  regions: z.array(ExchangeRegion).optional(),
});

export type ExchangeConnector = z.infer<typeof ExchangeConnector>;

export const ExchangeConnectors = z.array(ExchangeConnector);

export const Exchange = z.object({
  /** The stable identifier of the connection, which survives renames. */
  identifier: z.string(),
  name: z.string(),
  connector: z.string(),
  /** The exchange location the connection's data belongs to. */
  location: z.string(),
  krakenAccountType: KrakenAccountType.optional(),
  // An unknown region falls back to the default one rather than dropping the exchange.
  region: z.preprocess(
    val => (val === undefined || ExchangeRegion.safeParse(val).success ? val : 'global'),
    ExchangeRegion.optional(),
  ),
});

export type Exchange = z.infer<typeof Exchange>;

export const Exchanges = z.array(Exchange);

export type Exchanges = z.infer<typeof Exchanges>;

export interface ExchangeInfo {
  readonly location: string;
  readonly balances: AssetBalances;
  readonly total: BigNumber;
}

export type ExchangeData = Record<string, AssetBalances>;

export interface EditExchange {
  readonly exchange: Exchange;
  readonly newName?: string;
}

interface ExchangePayload {
  /** Set when editing an existing connection. */
  readonly identifier?: string;
  readonly name: string;
  /** The exchange connector; for exchanges it is spelled like the exchange's location. */
  readonly location: string;
  readonly apiKey: string;
  readonly apiSecret: string;
  readonly passphrase: string;
  readonly krakenAccountType?: KrakenAccountType;
  readonly krakenFuturesApiKey?: string;
  readonly krakenFuturesApiSecret?: string;
  readonly binanceMarkets?: string[];
  readonly binanceHistoryStartTs?: number;
  readonly region?: ExchangeRegion;
}

export interface ExchangeFormData extends ExchangePayload {
  readonly mode: 'edit' | 'add';
  readonly newName?: string;
}

const ExchangeSavingsEvent = z.object({
  amount: NumericString,
  asset: z.string().min(1),
  location: z.string(),
  timestamp: z.number(),
});

export type ExchangeSavingsEvent = z.infer<typeof ExchangeSavingsEvent>;

export const ExchangeSavingsCollectionResponse = CollectionCommonFields.extend({
  assets: z.array(z.string()),
  entries: z.array(ExchangeSavingsEvent),
  received: z.array(AssetBalance),
  totalValue: NumericString,
});

export type ExchangeSavingsCollectionResponse = z.infer<typeof ExchangeSavingsCollectionResponse>;

export interface ExchangeSavingsCollection extends Collection<ExchangeSavingsEvent> {
  assets: string[];
  received: AssetBalance[];
}

export interface ExchangeSavingsRequestPayload extends PaginationRequestPayload<ExchangeSavingsEvent> {
  readonly location: string;
  readonly fromTimestamp?: string | number;
  readonly toTimestamp?: string | number;
}
