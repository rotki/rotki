import type { MatchedKeyword } from '@/modules/core/table/filtering';

/** The wire keys the data issues table filters on, which the URL carries too. */
export const DataIssuesFilterKeys = {
  ACCOUNT: 'locationLabel',
  ASSET: 'asset',
  END: 'toTimestamp',
  KIND: 'kind',
  MANUAL_ONLY: 'manualOnly',
  START: 'fromTimestamp',
  STATE: 'state',
} as const;

/** URL and API query keys that scope the data issues list to a Realized PnL report. */
export const DataIssuesPnlScopeKeys = {
  END: 'pnlToTimestamp',
  EVENTS: 'pnlEventFilters',
  SCOPE: 'pnlReportScope',
  START: 'pnlFromTimestamp',
} as const;

type DataIssuesFilterKey = typeof DataIssuesFilterKeys[keyof typeof DataIssuesFilterKeys];

export type Filters = MatchedKeyword<DataIssuesFilterKey>;
