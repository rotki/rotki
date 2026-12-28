import type { LocationQuery } from 'vue-router';
import { z } from 'zod';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { locationLabelQuery, RouterLocationLabelsSchema } from '@/modules/core/table/route';

const single = z.union([z.string(), z.array(z.string()).transform(values => values[0])]);
const list = z.union([z.string().transform(value => [value]), z.array(z.string())]);

/** The History pills supported by PnL. The period picker owns both timestamps. */
export const PnlEventFilters = z.object({
  locationLabels: list,
  addresses: list,
  asset: single,
  counterparties: list,
  entryTypes: list,
  eventSubtypes: list,
  eventTypes: list,
  location: single,
  maxAmount: single,
  minAmount: single,
  notesSubstring: single,
  txRefs: list,
  validatorIndices: list,
}).partial();

export type PnlEventFilters = z.infer<typeof PnlEventFilters>;

/** Ignore bare URL keys and take the first value when a scalar key is repeated. */
export function readPnlFilters(query: LocationQuery): PnlEventFilters {
  const values: Record<string, string | string[]> = {};
  for (const [key, raw] of Object.entries(query)) {
    const items = (Array.isArray(raw) ? raw : [raw]).filter((item): item is string => !!item);
    if (items.length > 0)
      values[key] = items;
  }
  return PnlEventFilters.parse({ ...values, ...RouterLocationLabelsSchema.parse(values) });
}

export function pnlFilterQuery({ locationLabels, ...events }: PnlEventFilters): Record<string, string | string[]> {
  return { ...events, ...locationLabelQuery(locationLabels) };
}

export function pnlFilterKey(filter: PnlEventFilters & { fromTimestamp?: number; toTimestamp?: number } = {}): string {
  const { fromTimestamp, toTimestamp, ...events } = filter;
  const period = `${fromTimestamp ?? ''}:${toTimestamp ?? ''}`;
  return Object.keys(events).length > 0 ? period + JSON.stringify(events) : period;
}

export function pnlReportError(error: unknown): string {
  if (error instanceof ApiValidationError) {
    const messages = Object.values(error.errors).flat().filter(message => typeof message === 'string');
    if (messages.length > 0)
      return messages.join(' ');
  }
  return getErrorMessage(error);
}
