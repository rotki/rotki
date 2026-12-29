import { NumericString } from '@rotki/common';
import { z } from 'zod';

/** The event from which the balances of an account and asset stopped being processed. */
const HistoricalBalanceStop = z.object({
  eventIdentifier: z.number(),
  /** Null when the stopping event was deleted after the stop was recorded. */
  groupIdentifier: z.string().nullable(),
  /** The data issue of the stop, null when it has none. */
  issueId: z.number().nullable(),
  /** The kind of issue that stopped the bucket (open string so newer backend kinds still parse). */
  issueKind: z.string().nullish(),
});

export type HistoricalBalanceStop = z.infer<typeof HistoricalBalanceStop>;

export const HistoricalBalancesAtEventsResponse = z.object({
  entries: z.record(z.string(), z.object({
    processingRequired: z.boolean(),
    /** Set for an event at or after a stop: its buckets then hold the balance before the stop. */
    stop: HistoricalBalanceStop.nullable(),
    buckets: z.array(z.object({
      location: z.string(),
      protocol: z.string().nullable(),
      balance: NumericString,
    })),
  })),
});

export type HistoricalBalancesAtEventsResponse = z.infer<typeof HistoricalBalancesAtEventsResponse>;

const HistoricalBalanceEntry = z.object({
  location: z.string(),
  locationLabel: z.string().nullish(),
  protocol: z.string().nullish(),
  asset: z.string(),
  amount: NumericString,
  isLiability: z.boolean().optional(),
});

export type HistoricalBalanceEntry = z.infer<typeof HistoricalBalanceEntry>;

export const HistoricalBalancesResponse = z.object({
  processingRequired: z.boolean(),
  stale: z.boolean().optional(),
  entries: z.array(HistoricalBalanceEntry).optional().default([]),
});

export type HistoricalBalancesResponse = z.infer<typeof HistoricalBalancesResponse>;

export const CurrentHistoricalBalancesResponse = HistoricalBalancesResponse.extend({
  /** Processed balances exist even when every holding has returned to zero. */
  hasHistory: z.boolean().optional(),
  stale: z.boolean().default(false),
});

export type CurrentHistoricalBalancesResponse = z.infer<typeof CurrentHistoricalBalancesResponse>;

const HistoricalBalanceSeriesEntry = z.object({
  location: z.string(),
  locationLabel: z.string(),
  protocol: z.string().nullish(),
  asset: z.string(),
  times: z.array(z.number()),
  values: z.array(NumericString),
});

export const HistoricalBalanceSeriesResponse = z.object({
  processingRequired: z.boolean(),
  entries: z.array(HistoricalBalanceSeriesEntry).optional().default([]),
});

export type HistoricalBalanceSeriesResponse = z.infer<typeof HistoricalBalanceSeriesResponse>;

/** Narrows a balance-at-timestamp query to one account, asset or location. */
export interface HistoricalBalanceFilters {
  asset?: string;
  location?: string;
  locationLabel?: string;
}

/** Every asset an account has held at any time, as identifiers. */
export const HistoricalBalanceAssetsResponse = z.object({
  processingRequired: z.boolean(),
  entries: z.array(z.string()).default([]),
});

export type HistoricalBalanceAssetsResponse = z.infer<typeof HistoricalBalanceAssetsResponse>;

export interface HistoricalBalanceAssetsPayload {
  locationLabel: string;
  location?: string;
}

export interface HistoricalBalanceSeriesPayload {
  asset: string;
  locationLabel: string;
  location?: string;
  protocol?: string;
  fromTimestamp?: number;
  toTimestamp?: number;
}

export const HistoricalBalanceDivergenceEvent = z.object({
  eventIdentifier: z.number().nullable(),
  groupIdentifier: z.string().nullable(),
  txHash: z.string().nullable(),
  /** Seconds, unlike the millisecond timestamps of history events. */
  timestamp: z.number(),
  blockNumber: z.number(),
  trackedBalance: NumericString,
  onchainBalance: NumericString,
  difference: NumericString,
});

export type HistoricalBalanceDivergenceEvent = z.infer<typeof HistoricalBalanceDivergenceEvent>;

const HistoricalBalanceDivergenceProbe = z.object({
  eventIndex: z.number(),
  matches: z.boolean(),
  event: HistoricalBalanceDivergenceEvent,
});

export const HistoricalBalanceDivergenceResponse = z.object({
  status: z.enum(['diverged', 'diverged_from_start', 'diverged_before_period', 'no_divergence', 'no_checkpoints']),
  location: z.string(),
  address: z.string(),
  asset: z.string(),
  totalEvents: z.number(),
  tolerance: NumericString,
  firstDiverged: HistoricalBalanceDivergenceEvent.nullable(),
  lastMatching: HistoricalBalanceDivergenceEvent.nullable(),
  probes: z.array(HistoricalBalanceDivergenceProbe),
});

export type HistoricalBalanceDivergenceResponse = z.infer<typeof HistoricalBalanceDivergenceResponse>;

export interface HistoricalBalanceDivergencePayload {
  issueId?: number;
  evmChain: string;
  address: string;
  asset: string;
  tolerance?: string;
  /** Inclusive lower bound in seconds. */
  fromTimestamp?: number;
  /** Inclusive upper bound in seconds. */
  toTimestamp?: number;
}
