import type { RuiIcons } from '@rotki/ui-library';
import type { ActionDataEntry } from '@/modules/core/common/action';
import { z } from 'zod';

/** The regional entities an exchange can have, each served by its own API endpoint. */
export const ExchangeRegion = z.enum(['global', 'eea', 'europe', 'us']);

export type ExchangeRegion = z.infer<typeof ExchangeRegion>;

export interface TradeLocationData {
  readonly identifier: string;
  readonly name: string;
  readonly icon?: RuiIcons | null;
  readonly image?: string | null;
  readonly detailPath?: string | null;
}

export type AllLocation = Record<
  string,
  Omit<ActionDataEntry, 'identifier'> & {
    isExchange?: boolean;
    exchangeDetails?: {
      isExchangeWithPassphrase?: boolean;
      isExchangeWithKey?: boolean;
      isExchangeWithoutApiSecret?: boolean;
      experimental?: boolean;
      regions?: ExchangeRegion[];
    };
  }
>;

const ExchangeDetailsSchema = z.object({
  isExchangeWithPassphrase: z.boolean().optional(),
  isExchangeWithKey: z.boolean().optional(),
  isExchangeWithoutApiSecret: z.boolean().optional(),
  experimental: z.boolean().optional(),
  // The exchange's own regions, the default one first.
  regions: z.array(ExchangeRegion).optional(),
});

const AllLocationEntrySchema = z.object({
  label: z.string().optional(),
  icon: z.string().optional(),
  image: z.string().optional(),
  darkmodeImage: z.string().optional(),
  color: z.string().optional(),
  detailPath: z.string().optional(),
  isExchange: z.boolean().optional(),
  exchangeDetails: ExchangeDetailsSchema.optional(),
});

const AllLocationSchema = z.record(z.string(), AllLocationEntrySchema);

export const AllLocationResponseSchema = z.object({
  locations: AllLocationSchema,
});

export type AllLocationResponse = z.infer<typeof AllLocationResponseSchema>;

const LocationLabelSchema = z.object({
  location: z.string(),
  locationLabel: z.string(),
});

export type LocationLabel = z.infer<typeof LocationLabelSchema>;

export const LocationLabelsSchema = z.array(LocationLabelSchema);
