import { server } from '@test/setup-files/server';
import { type DefaultBodyType, http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { PnlExportFile } from '@/modules/history/pnl/types';
import { buildPnlExportFilename, usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

vi.mock('@/modules/core/common/file/download', () => ({
  downloadFileByBlob: vi.fn(),
}));

const backendUrl = process.env.VITE_BACKEND_URL;

const summaryWireResponse = {
  applied_rules: [
    {
      accounting_treatment: null,
      count_cost_basis_pnl: true,
      count_entire_amount_spend: false,
      counterparty: null,
      event_ids: null,
      event_subtype: 'spend',
      event_type: 'trade',
      identifier: 1,
      matched_events: 2,
      pnl_impact: '320.5',
      scope: 'default',
      taxable: true,
    },
  ],
  breakdowns: {
    by_asset: [
      {
        basis_removed: '1000',
        key: 'ETH',
        num_events: 2,
        num_unpriced_events: 0,
        proceeds: '1320.5',
        realized_pnl: '320.5',
        taxfree_pnl: '0',
        total_pnl: '320.5',
      },
    ],
    by_category: [
      {
        basis_removed: '1000',
        key: 'disposal',
        num_events: 2,
        num_unpriced_events: 0,
        proceeds: '1320.5',
        realized_pnl: '320.5',
        taxfree_pnl: '0',
        total_pnl: '320.5',
      },
    ],
    by_location: [],
    by_month: [
      {
        basis_removed: '1000',
        key: '2025-03',
        num_events: 2,
        num_unpriced_events: 0,
        proceeds: '1320.5',
        realized_pnl: '320.5',
        taxfree_pnl: '0',
        total_pnl: '320.5',
      },
    ],
  },
  export_counts: {
    acquisitions_and_transfers: 4,
    lot_disposals: 2,
    pnl_events: 2,
    rules_and_settings: 11,
    summary: 5,
  },
  health: {
    open_data_issues: {
      by_kind: {
        negative_balance: 1,
        unmatched_bridge: 2,
      },
      total: 3,
    },
    stale: false,
    unprocessed_from_ts: null,
  },
  insights: {
    deductible_fees: '-5.25',
    largest_loss: null,
    top_gainer: { asset: 'ETH', total_pnl: '320.5' },
  },
  method: 'fifo',
  profit_currency: 'USD',
  settings: {
    cost_basis_method: 'fifo',
    eth_staking_taxable_after_withdrawal_enabled: false,
    include_crypto2crypto: true,
    include_fees_in_cost_basis: true,
    include_gas_costs: true,
    main_currency: 'USD',
    taxfree_after_period: 31536000,
    treat_eth2_as_eth: true,
  },
  totals: {
    basis_removed: '1000',
    disposals_taxable_pnl: '320.5',
    fees_taxable_pnl: '-5.25',
    income_taxable_pnl: '0',
    lots_consumed_count: 2,
    num_events: 2,
    num_unpriced_events: 0,
    proceeds: '1320.5',
    taxable_pnl: '315.25',
    taxfree_lots_count: 0,
    taxfree_pnl: '0',
    total_pnl: '315.25',
  },
  unruled_events_count: 0,
};

describe('buildPnlExportFilename', () => {
  it('should use the file name directly when exporting a single CSV', () => {
    expect(buildPnlExportFilename({
      ...getQuarterUtcBounds(2025, Quarter.ALL),
      files: [PnlExportFile.LOT_DISPOSALS],
      method: CostBasisMethod.FIFO,
      profitCurrency: 'USD',
    })).toBe('lot_disposals.csv');
  });

  it('should build backend-compatible zip archive names for full year, quarter, all-time, and open-ended bounds', () => {
    expect(buildPnlExportFilename({
      ...getQuarterUtcBounds(2025, Quarter.ALL),
      files: [PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY],
      method: CostBasisMethod.FIFO,
      profitCurrency: 'USD',
    })).toBe('rotki_pnl_2025_usd_fifo.zip');

    expect(buildPnlExportFilename({
      ...getQuarterUtcBounds(2025, Quarter.Q1),
      files: [PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY],
      method: CostBasisMethod.HIFO,
      profitCurrency: 'EUR',
    })).toBe('rotki_pnl_20250101_to_20250331_eur_hifo.zip');

    expect(buildPnlExportFilename({
      files: [PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY],
      method: CostBasisMethod.FIFO,
      profitCurrency: 'USD',
    })).toBe('rotki_pnl_all_time_usd_fifo.zip');

    expect(buildPnlExportFilename({
      files: [PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY],
      fromTimestamp: Math.floor(Date.UTC(2025, 2, 15) / 1000),
      method: CostBasisMethod.LIFO,
      profitCurrency: 'GBP',
    })).toBe('rotki_pnl_from_20250315_gbp_lifo.zip');
  });
});

describe('usePnlReportApi', () => {
  beforeEach(() => {
    vi.mocked(downloadFileByBlob).mockReset();
  });

  it('should post snake_case filters and preserve snake_case enum keys in byKind and exportCounts', async () => {
    let capturedBody: DefaultBodyType = null;
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, async ({ request }) => {
      capturedBody = await request.json();
      return HttpResponse.json({ message: '', result: summaryWireResponse });
    }));

    const result = await usePnlReportApi().fetchPnlSummary({
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });

    expect(capturedBody).toEqual({
      from_timestamp: 1735689600,
      to_timestamp: 1767225599,
    });
    expect(result.profitCurrency).toBe('USD');
    expect(result.method).toBe(CostBasisMethod.FIFO);
    expect(result.totals.totalPnl.toString()).toBe('315.25');
    expect(result.health.openDataIssues.byKind).toEqual({
      negative_balance: 1,
      unmatched_bridge: 2,
    });
    expect(result.exportCounts).toEqual({
      acquisitions_and_transfers: 4,
      lot_disposals: 2,
      pnl_events: 2,
      rules_and_settings: 11,
      summary: 5,
    });
  });

  it('should export files to a local directory in Electron mode', async () => {
    let capturedBody: DefaultBodyType = null;
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/export`, async ({ request }) => {
      capturedBody = await request.json();
      return HttpResponse.json({
        message: '',
        result: { files: ['/tmp/out/pnl_events.csv', '/tmp/out/summary.csv'] },
      });
    }));

    const response = await usePnlReportApi().exportPnlReportToDirectory({
      directoryPath: '/tmp/out',
      files: [PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY],
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });

    expect(capturedBody).toEqual({
      directory_path: '/tmp/out',
      files: ['pnl_events', 'summary'],
      from_timestamp: 1735689600,
      to_timestamp: 1767225599,
    });
    expect(response.files).toEqual(['/tmp/out/pnl_events.csv', '/tmp/out/summary.csv']);
  });

  it('should download the streamed CSV or ZIP blob in web mode', async () => {
    let capturedBody: DefaultBodyType = null;
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/export`, async ({ request }) => {
      capturedBody = await request.json();
      return new HttpResponse('event_id,date\n1,2025-03-01\n', {
        headers: { 'content-type': 'text/csv' },
        status: 200,
      });
    }));

    const result = await usePnlReportApi().downloadPnlReport(
      { files: [PnlExportFile.PNL_EVENTS], fromTimestamp: 1735689600 },
      'pnl_events.csv',
    );

    expect(capturedBody).toEqual({
      files: ['pnl_events'],
      from_timestamp: 1735689600,
    });
    expect(result).toEqual({ success: true });
    expect(downloadFileByBlob).toHaveBeenCalledTimes(1);
    const [blob, filename] = vi.mocked(downloadFileByBlob).mock.calls[0];
    expect(blob).toBeInstanceOf(Blob);
    expect(filename).toBe('pnl_events.csv');
  });

  it('should surface the backend error message when web download fails', async () => {
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/export`, () =>
      HttpResponse.json(
        { message: 'Cost basis is stale and must be reprocessed before exporting.', result: null },
        { status: 409 },
      )));

    const result = await usePnlReportApi().downloadPnlReport(
      { files: [PnlExportFile.PNL_EVENTS] },
      'pnl_events.csv',
    );

    expect(result).toEqual({
      message: 'Cost basis is stale and must be reprocessed before exporting.',
      success: false,
    });
    expect(downloadFileByBlob).not.toHaveBeenCalled();
  });
});
