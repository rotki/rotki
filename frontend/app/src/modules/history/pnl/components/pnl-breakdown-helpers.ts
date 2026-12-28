import type { RouteLocationRaw } from 'vue-router';
import { type MessageKey, msg } from '@/message-key';
import { locationLabelQuery } from '@/modules/core/table/route';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import { formatUtcMonth } from '@/modules/history/pnl/pnl-period';
import { type PnlBreakdownRow, type PnlBreakdowns, PnlEventCategory, type PnlSummaryFilter } from '@/modules/history/pnl/types';

export const PnlBreakdownTab = {
  ASSET: 'asset',
  CATEGORY: 'category',
  LOCATION: 'location',
  MONTH: 'month',
} as const;

export type PnlBreakdownTab = typeof PnlBreakdownTab[keyof typeof PnlBreakdownTab];

export interface BreakdownTabConfig {
  columnLabelKey: MessageKey;
  field: Exclude<keyof PnlBreakdowns, 'byAccount' | 'byHoldingPeriod'>;
  tab: PnlBreakdownTab;
  tabLabelKey: MessageKey;
  testId: string;
}

export interface MoneyColumnConfig {
  bold?: boolean;
  footerTestId: string;
  labelKey: MessageKey;
  pnl?: boolean;
  rowKey: 'basisRemoved' | 'proceeds' | 'realizedPnl' | 'taxfreePnl' | 'totalPnl';
  totalKey: 'basisRemoved' | 'proceeds' | 'taxablePnl' | 'taxfreePnl' | 'totalPnl';
}

export const BREAKDOWN_TABS: readonly BreakdownTabConfig[] = [
  {
    columnLabelKey: msg.$t('common.category'),
    field: 'byCategory',
    tab: PnlBreakdownTab.CATEGORY,
    tabLabelKey: msg.$t('history.pnl.breakdown.tabs.by_category'),
    testId: 'pnl-breakdown-tab-category',
  },
  {
    columnLabelKey: msg.$t('common.asset'),
    field: 'byAsset',
    tab: PnlBreakdownTab.ASSET,
    tabLabelKey: msg.$t('history.pnl.breakdown.tabs.by_asset'),
    testId: 'pnl-breakdown-tab-asset',
  },
  {
    columnLabelKey: msg.$t('common.location'),
    field: 'byLocation',
    tab: PnlBreakdownTab.LOCATION,
    tabLabelKey: msg.$t('history.pnl.breakdown.tabs.by_location'),
    testId: 'pnl-breakdown-tab-location',
  },
  {
    columnLabelKey: msg.$t('history.pnl.breakdown.columns.month'),
    field: 'byMonth',
    tab: PnlBreakdownTab.MONTH,
    tabLabelKey: msg.$t('history.pnl.breakdown.tabs.by_month'),
    testId: 'pnl-breakdown-tab-month',
  },
];

export const MONEY_COLUMNS: readonly MoneyColumnConfig[] = [
  {
    footerTestId: 'pnl-breakdown-total-proceeds',
    labelKey: msg.$t('history.pnl.breakdown.columns.proceeds'),
    rowKey: 'proceeds',
    totalKey: 'proceeds',
  },
  {
    footerTestId: 'pnl-breakdown-total-cost-basis',
    labelKey: msg.$t('history.pnl.breakdown.columns.cost_basis'),
    rowKey: 'basisRemoved',
    totalKey: 'basisRemoved',
  },
  {
    footerTestId: 'pnl-breakdown-total-taxfree',
    labelKey: msg.$t('history.pnl.breakdown.columns.taxfree_pnl'),
    pnl: true,
    rowKey: 'taxfreePnl',
    totalKey: 'taxfreePnl',
  },
  {
    bold: true,
    footerTestId: 'pnl-breakdown-total-taxable',
    labelKey: msg.$t('history.pnl.breakdown.columns.taxable_pnl'),
    pnl: true,
    rowKey: 'realizedPnl',
    totalKey: 'taxablePnl',
  },
  {
    bold: true,
    footerTestId: 'pnl-breakdown-total-pnl',
    labelKey: msg.$t('history.pnl.breakdown.columns.total_pnl'),
    pnl: true,
    rowKey: 'totalPnl',
    totalKey: 'totalPnl',
  },
];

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

export const BREAKDOWN_PAGINATION_THRESHOLD = 25;

export interface BreakdownAssetInfo {
  name?: string | null;
  symbol?: string | null;
}

/**
 * Filters `By Asset` breakdown rows against the asset identifier and resolved symbol/name.
 */
export function filterAssetBreakdownRows(
  rows: readonly PnlBreakdownRow[],
  query: string,
  resolveAsset: (assetId: string) => BreakdownAssetInfo | null | undefined,
): readonly PnlBreakdownRow[] {
  const normalized = query.trim().toLocaleLowerCase();
  if (normalized.length === 0)
    return rows;

  return rows.filter((row) => {
    if (row.key.toLocaleLowerCase().includes(normalized))
      return true;
    const info = resolveAsset(row.key);
    const symbolMatch = info?.symbol?.toLocaleLowerCase().includes(normalized) ?? false;
    const nameMatch = info?.name?.toLocaleLowerCase().includes(normalized) ?? false;
    return symbolMatch || nameMatch;
  });
}

export function isPnlEventCategory(value: string): value is PnlEventCategory {
  return Object.hasOwn(CATEGORY_META, value);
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
export function formatMonthKey(monthKey: string, locale?: string): string {
  const range = parseMonthUtcRange(monthKey);
  if (!range)
    return monthKey;

  return formatUtcMonth(new Date(range.start * 1000), {
    locale,
    month: 'long',
    year: 'numeric',
  });
}

export interface CostBasisEventsRouteOptions extends PnlSummaryFilter {
  eventSubtype?: string;
  locationLabel?: string;
}

/**
 * Builds the `/history/events/` route location with `overlay=cost_basis` and optional period/slice query params.
 */
export function buildCostBasisEventsRoute({
  asset,
  eventSubtype,
  eventTypes,
  fromTimestamp,
  location,
  locationLabel,
  locationLabels,
  toTimestamp,
  ...events
}: CostBasisEventsRouteOptions): RouteLocationRaw {
  const query: Record<string, string | string[]> = {
    ...events,
    ...locationLabelQuery(locationLabel ?? locationLabels),
    overlay: OverlayMode.COST_BASIS,
  };

  if (fromTimestamp !== undefined)
    query[HistoryEventFilterKeys.START] = String(fromTimestamp);
  if (toTimestamp !== undefined) {
    query[HistoryEventFilterKeys.END] = String(toTimestamp);
    query.inclusiveEndSecond = 'true';
  }
  if (asset !== undefined)
    query[HistoryEventFilterKeys.ASSET] = asset;
  if (location !== undefined)
    query[HistoryEventFilterKeys.LOCATION] = location;
  if (eventTypes !== undefined)
    query[HistoryEventFilterKeys.EVENT_TYPE] = eventTypes;
  if (eventSubtype !== undefined)
    query[HistoryEventFilterKeys.EVENT_SUBTYPE] = eventSubtype;

  return {
    name: '/history/events/',
    query,
  };
}

export interface BreakdownInspectRouteOptions extends PnlSummaryFilter {
  rowKey: string;
  tab: PnlBreakdownTab;
}

function resolveInspectTimestamps({
  fromTimestamp,
  rowKey,
  tab,
  toTimestamp,
}: BreakdownInspectRouteOptions): { end?: number; start?: number } {
  if (tab !== PnlBreakdownTab.MONTH)
    return { end: toTimestamp, start: fromTimestamp };

  const monthRange = parseMonthUtcRange(rowKey);
  if (!monthRange)
    return { end: toTimestamp, start: fromTimestamp };

  const clampedStart = fromTimestamp !== undefined ? Math.max(monthRange.start, fromTimestamp) : monthRange.start;
  const clampedEnd = toTimestamp !== undefined ? Math.min(monthRange.end, toTimestamp) : monthRange.end;
  return clampedStart <= clampedEnd
    ? { end: clampedEnd, start: clampedStart }
    : monthRange;
}

/**
 * Builds the `/history/events/` route location for a breakdown row with matching period and slice filters.
 */
export function buildBreakdownInspectRoute(options: BreakdownInspectRouteOptions): RouteLocationRaw {
  const { rowKey, tab, ...filter } = options;
  const { end, start } = resolveInspectTimestamps(options);

  return buildCostBasisEventsRoute({
    ...filter,
    asset: tab === PnlBreakdownTab.ASSET ? rowKey : filter.asset,
    fromTimestamp: start,
    location: tab === PnlBreakdownTab.LOCATION ? rowKey : filter.location,
    toTimestamp: end,
  });
}
