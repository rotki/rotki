import type { ActionStatus } from '@/modules/core/common/action';
import type { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { DOWNLOAD_TIMEOUT } from '@/modules/core/api/constants';
import { api } from '@/modules/core/api/rotki-api';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { transformFilters } from '@/modules/core/table/param-sources';
import { buildPeriodSlug } from '@/modules/history/pnl/pnl-period';
import {
  type PnlExportDirectoryRequest,
  type PnlExportDirectoryResponse,
  PnlExportDirectoryResponseSchema,
  type PnlExportDownloadRequest,
  type PnlExportFile,
  type PnlReportSummary,
  PnlReportSummarySchema,
  type PnlSummaryFilter,
} from '@/modules/history/pnl/types';

export interface PnlExportFilenameOptions extends PnlSummaryFilter {
  files: readonly PnlExportFile[];
  method: CostBasisMethod;
  profitCurrency: string;
}

/**
 * Computes the download filename matching the backend `Content-Disposition` convention:
 * a single CSV uses `<file>.csv`, while multiple files use `rotki_pnl_<period>_<ccy>_<method>.zip`.
 */
export function buildPnlExportFilename({
  files,
  fromTimestamp,
  method,
  profitCurrency,
  toTimestamp,
}: PnlExportFilenameOptions): string {
  if (files.length === 1)
    return `${files[0]}.csv`;

  const periodSlug = buildPeriodSlug({ fromTimestamp, toTimestamp });
  return `rotki_pnl_${periodSlug}_${profitCurrency.toLowerCase()}_${method.toLowerCase()}.zip`;
}

interface UsePnlReportApiReturn {
  downloadPnlReport: (payload: PnlExportDownloadRequest, filename: string) => Promise<ActionStatus>;
  exportPnlReportToDirectory: (payload: PnlExportDirectoryRequest) => Promise<PnlExportDirectoryResponse>;
  fetchPnlSummary: (filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>;
}

function requestBody(filter: PnlSummaryFilter): Record<string, unknown> {
  return transformFilters({ ...filter }, ['entryTypes']);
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
    const response = await api.post('/history/events/pnl/summary', requestBody(filter), {
      signal,
      skipCamelCaseKeys: ['by_kind', 'export_counts'],
    });
    return PnlReportSummarySchema.parse(response);
  }

  /**
   * Writes the selected PnL CSV files directly into a user-chosen local directory (Electron).
   *
   * @remarks
   * The backend answers only after the files are written, so this waits as long as a download does.
   */
  async function exportPnlReportToDirectory(payload: PnlExportDirectoryRequest): Promise<PnlExportDirectoryResponse> {
    const response = await api.post('/history/events/pnl/export', requestBody(payload), { timeout: DOWNLOAD_TIMEOUT });
    return PnlExportDirectoryResponseSchema.parse(response);
  }

  /**
   * Downloads the selected PnL CSV or ZIP archive from the backend (web).
   */
  async function downloadPnlReport(payload: PnlExportDownloadRequest, filename: string): Promise<ActionStatus> {
    try {
      const blob = await api.fetchBlob('/history/events/pnl/export', {
        body: requestBody(payload),
        method: 'POST',
      });
      downloadFileByBlob(blob, filename);
      return { success: true };
    }
    catch (error: unknown) {
      return { message: getErrorMessage(error), success: false };
    }
  }

  return {
    downloadPnlReport,
    exportPnlReportToDirectory,
    fetchPnlSummary,
  };
}
