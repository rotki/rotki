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
   * `by_kind` is a map keyed by `IssueKind` enum values, so nested camelCase conversion is skipped
   * for that key.
   */
  async function fetchPnlSummary(filter: PnlSummaryFilter = {}, signal?: AbortSignal): Promise<PnlReportSummary> {
    const response = await api.post('/history/events/pnl/summary', filter, {
      signal,
      skipCamelCaseKeys: ['by_kind'],
    });
    return PnlReportSummarySchema.parse(response);
  }

  return {
    fetchPnlSummary,
  };
}
