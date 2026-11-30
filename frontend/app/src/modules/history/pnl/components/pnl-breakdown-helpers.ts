import type { RouteLocationRaw } from 'vue-router';
import { type BigNumber, Zero } from '@rotki/common';
import { type MessageKey, msg } from '@/message-key';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import { type PnlBreakdownRow, PnlEventCategory } from '@/modules/history/pnl/types';

export const PnlBreakdownTab = {
  ASSET: 'asset',
  CATEGORY: 'category',
  LOCATION: 'location',
  MONTH: 'month',
} as const;

export type PnlBreakdownTab = typeof PnlBreakdownTab[keyof typeof PnlBreakdownTab];

export interface PnlBreakdownTotals {
  basisRemoved: BigNumber;
  numEvents: number;
  proceeds: BigNumber;
  realizedPnl: BigNumber;
  taxfreePnl: BigNumber;
  totalPnl: BigNumber;
}

export interface CategoryMeta {
  descriptionKey: MessageKey;
  titleKey: MessageKey;
}

export const CATEGORY_META: Record<PnlEventCategory, CategoryMeta> = {
  [PnlEventCategory.DISPOSAL]: {
    descriptionKey: msg.$t('history.pnl.breakdown.categories.disposal.description'),
    titleKey: msg.$t('history.pnl.breakdown.categories.disposal.title'),
  },
  [PnlEventCategory.FEE]: {
    descriptionKey: msg.$t('history.pnl.breakdown.categories.fee.description'),
    titleKey: msg.$t('history.pnl.breakdown.categories.fee.title'),
  },
  [PnlEventCategory.INCOME]: {
    descriptionKey: msg.$t('history.pnl.breakdown.categories.income.description'),
    titleKey: msg.$t('history.pnl.breakdown.categories.income.title'),
  },
  [PnlEventCategory.STAKING_REWARD]: {
    descriptionKey: msg.$t('history.pnl.breakdown.categories.staking_reward.description'),
    titleKey: msg.$t('history.pnl.breakdown.categories.staking_reward.title'),
  },
};

const MONTH_KEY_PATTERN = /^(\d{4})-(\d{2})$/;
const UTC_MONTH_FORMATTER = new Intl.DateTimeFormat('en', {
  month: 'long',
  timeZone: 'UTC',
  year: 'numeric',
});

export function isPnlEventCategory(value: string): value is PnlEventCategory {
  return value in CATEGORY_META;
}

/**
 * Parses a `YYYY-MM` UTC month key into its inclusive start and end Unix timestamps in seconds.
 */
function parseMonthUtcRange(monthKey: string): { end: number; start: number } | null {
  const match = MONTH_KEY_PATTERN.exec(monthKey);
  if (!match)
    return null;

  const year = Number(match[1]);
  const month = Number(match[2]);
  if (month < 1 || month > 12)
    return null;

  const start = Math.floor(Date.UTC(year, month - 1, 1) / 1000);
  const end = Math.floor(Date.UTC(year, month, 1) / 1000) - 1;
  return { end, start };
}

/**
 * Formats a `YYYY-MM` UTC key as a readable month label (e.g. `January 2025`), falling back to the raw key.
 */
export function formatMonthKey(monthKey: string): string {
  const range = parseMonthUtcRange(monthKey);
  if (!range)
    return monthKey;

  return UTC_MONTH_FORMATTER.format(new Date(range.start * 1000));
}

/**
 * Sums breakdown rows using exact `BigNumber` arithmetic so the total footer reconciles with backend figures.
 */
export function sumBreakdownRows(rows: readonly PnlBreakdownRow[]): PnlBreakdownTotals {
  let numEvents = 0;
  let proceeds: BigNumber = Zero;
  let basisRemoved: BigNumber = Zero;
  let taxfreePnl: BigNumber = Zero;
  let realizedPnl: BigNumber = Zero;
  let totalPnl: BigNumber = Zero;

  for (const row of rows) {
    numEvents += row.numEvents;
    proceeds = proceeds.plus(row.proceeds);
    basisRemoved = basisRemoved.plus(row.basisRemoved);
    taxfreePnl = taxfreePnl.plus(row.taxfreePnl);
    realizedPnl = realizedPnl.plus(row.realizedPnl);
    totalPnl = totalPnl.plus(row.totalPnl);
  }

  return { basisRemoved, numEvents, proceeds, realizedPnl, taxfreePnl, totalPnl };
}

export interface BreakdownInspectRouteOptions {
  fromTimestamp?: number;
  row: PnlBreakdownRow;
  tab: PnlBreakdownTab;
  toTimestamp?: number;
}

function resolveInspectTimestamps({
  fromTimestamp,
  row,
  tab,
  toTimestamp,
}: BreakdownInspectRouteOptions): { end?: number; start?: number } {
  if (tab !== PnlBreakdownTab.MONTH)
    return { end: toTimestamp, start: fromTimestamp };

  const monthRange = parseMonthUtcRange(row.key);
  if (!monthRange)
    return { end: toTimestamp, start: fromTimestamp };

  const clampedStart = fromTimestamp !== undefined ? Math.max(monthRange.start, fromTimestamp) : monthRange.start;
  const clampedEnd = toTimestamp !== undefined ? Math.min(monthRange.end, toTimestamp) : monthRange.end;
  return clampedStart < clampedEnd
    ? { end: clampedEnd, start: clampedStart }
    : monthRange;
}

/**
 * Builds the `/history/events/` route location with `overlay=cost_basis` and matching period/slice query params.
 */
export function buildBreakdownInspectRoute(options: BreakdownInspectRouteOptions): RouteLocationRaw {
  const { row, tab } = options;
  const { end, start } = resolveInspectTimestamps(options);
  const query: Record<string, string> = {
    overlay: OverlayMode.COST_BASIS,
  };

  if (start !== undefined)
    query[HistoryEventFilterKeys.START] = String(start);
  if (end !== undefined)
    query[HistoryEventFilterKeys.END] = String(end);

  if (tab === PnlBreakdownTab.ASSET)
    query[HistoryEventFilterKeys.ASSET] = row.key;
  else if (tab === PnlBreakdownTab.LOCATION)
    query[HistoryEventFilterKeys.LOCATION] = row.key;

  return {
    name: '/history/events/',
    query,
  };
}
