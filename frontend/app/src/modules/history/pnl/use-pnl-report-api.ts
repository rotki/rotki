import { api } from '@/modules/core/api/rotki-api';
import {
  type PnlReportSummary,
  PnlReportSummarySchema,
  type PnlSummaryFilter,
} from '@/modules/history/pnl/types';

interface UsePnlReportApiReturn {
  fetchPnlSummary: (filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>;
}

export function usePnlReportApi(): UsePnlReportApiReturn {
  /**
   * Fetches the aggregated PnL report summary for the requested period.
   *
   * @remarks
   * `by_kind` and `export_counts` are maps keyed by enum values (`IssueKind` and `PnlExportFile`),
   * so nested camelCase conversion is skipped for those keys.
   */
  async function fetchPnlSummary(filter: PnlSummaryFilter = {}, signal?: AbortSignal): Promise<PnlReportSummary> {
    const response = await api.post('/history/events/pnl/summary', filter, {
      signal,
      skipCamelCaseKeys: ['by_kind', 'export_counts'],
    });
    return PnlReportSummarySchema.parse(response);
  }

  return {
    fetchPnlSummary,
  };
}
