import { server } from '@test/setup-files/server';
import { type DefaultBodyType, http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { DOWNLOAD_TIMEOUT } from '@/modules/core/api/constants';
import { api } from '@/modules/core/api/rotki-api';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { PnlExportFile } from '@/modules/history/pnl/types';
import { buildPnlExportFilename, usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { AccountingTreatment } from '@/modules/settings/types/accounting';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { CostBasisMethod, LiquidityPoolProfitCalculationMethod } from '@/modules/settings/types/user-settings';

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
      pnl_impact: '320.567890123456789',
      scope: 'default',
      taxable: true,
    },
    {
      accounting_treatment: 'liquidity pool',
      count_cost_basis_pnl: false,
      count_entire_amount_spend: false,
      counterparty: 'curve',
      event_ids: null,
      event_subtype: 'return wrapped',
      event_type: 'spend',
      identifier: 2,
      matched_events: 1,
      pnl_impact: '0',
      scope: 'protocol',
      taxable: false,
    },
  ],
  breakdowns: {
    by_account: [{
      assets: [{ amount_disposed: '0.125', asset: 'ETH', basis_removed: '1000', event_asset: 'ETH', event_location_label: 'Main', proceeds: '1320.5', total_pnl: '320.5', unpriced: false }],
      basis_removed: '1000',
      key: 'main',
      location: 'kraken',
      location_label: 'Main',
      num_events: 2,
      num_unpriced_events: 0,
      proceeds: '1320.5',
      realized_pnl: '320.5',
      taxfree_pnl: '0',
      total_pnl: '320.5',
    }],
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
    by_category: [],
    by_location: [],
    by_month: [],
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
      by_kind: { negative_balance: 1, unmatched_bridge: 2 },
      total: 3,
    },
    stale: false,
    unprocessed_from_ts: null,
  },
  insights: {
    largest_loss: null,
    net_fee_pnl: '-5.25',
    top_gainer: { asset: 'ETH', total_pnl: '320.5' },
  },
  method: 'fifo',
  profit_currency: 'USD',
  rules_attribution_complete: true,
  settings: {
    cost_basis_method: 'fifo',
    eth_staking_taxable_after_withdrawal_enabled: false,
    include_crypto2crypto: true,
    include_fees_in_cost_basis: true,
    include_gas_costs: true,
    lp_profit_calculation_method: 'hybrid',
    main_currency: 'USD',
    negative_balance_dust_threshold: '0.0001',
    taxfree_after_period: 31536000,
    treat_eth2_as_eth: true,
    wallet_based_cost_tracking: true,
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
  unruled_event_groups: [{
    counterparty: null,
    count: 1,
    default_rule_count: 1,
    event_subtype: 'reward',
    event_type: 'receive',
    events: [{
      amount: '0.750000000000000001',
      asset: 'ETH',
      event_identifier: 409,
      location: 'ethereum',
      timestamp: 1747440000000,
    }],
  }],
  unruled_events_count: 1,
};

vi.mock('@/modules/core/common/file/download', () => ({
  downloadFileByBlob: vi.fn<(blob: Blob, filename: string) => void>(),
}));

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
  it('should post snake_case filters, parse BigNumbers, and preserve snake_case enum keys in byKind', async () => {
    const capturedBodies: DefaultBodyType[] = [];
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, async ({ request }) => {
      capturedBodies.push(await request.json());
      return HttpResponse.json({ message: '', result: summaryWireResponse });
    }));

    const result = await usePnlReportApi().fetchPnlSummary({
      entryTypes: ['!evm event'],
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });
    await usePnlReportApi().fetchPnlSummary();

    expect(capturedBodies).toEqual([
      { entry_types: { behaviour: 'exclude', values: ['evm event'] }, from_timestamp: 1735689600, to_timestamp: 1767225599 },
      {},
    ]);
    expect(result.profitCurrency).toBe('USD');
    expect(result.method).toBe(CostBasisMethod.FIFO);
    expect(result.rulesAttributionComplete).toBe(true);
    expect(result.appliedRules[0].pnlImpact.toString()).toBe('320.567890123456789');
    expect(result.unruledEventGroups).toMatchObject([{
      counterparty: null,
      count: 1,
      defaultRuleCount: 1,
      eventSubtype: 'reward',
      eventType: 'receive',
      events: [{
        asset: 'ETH',
        eventIdentifier: 409,
        location: 'ethereum',
        timestamp: 1747440000000,
      }],
    }]);
    expect(result.unruledEventGroups[0].events[0].amount.toFixed()).toBe('0.750000000000000001');
    expect(result.appliedRules[1].accountingTreatment).toBe(AccountingTreatment.LIQUIDITY_POOL);
    expect(result.settings.lpProfitCalculationMethod).toBe(LiquidityPoolProfitCalculationMethod.HYBRID);
    expect(result.settings.walletBasedCostTracking).toBe(true);
    const account = result.breakdowns.byAccount?.[0];
    expect(account?.locationLabel).toBe('Main');
    expect(account?.assets[0].amountDisposed.toFixed()).toBe('0.125');
    expect(account?.assets[0].totalPnl.toFixed()).toBe('320.5');
    expect(result.breakdowns.byAccount?.[0].basisRemoved.toFixed()).toBe('1000');
    expect(result.settings.negativeBalanceDustThreshold.toString()).toBe('0.0001');
    expect(result.insights.netFeePnl.toString()).toBe('-5.25');
    expect(result.totals.totalPnl.toString()).toBe('315.25');
    expect(result.health.openDataIssues.byKind).toEqual({
      negative_balance: 1,
      unmatched_bridge: 2,
    });
  });

  it('should reject responses with invalid enum values', async () => {
    const invalidPayloads = [
      { ...summaryWireResponse, method: 'unknown' },
      { ...summaryWireResponse, applied_rules: [{ ...summaryWireResponse.applied_rules[0], scope: 'global' }] },
      { ...summaryWireResponse, applied_rules: [{ ...summaryWireResponse.applied_rules[0], accounting_treatment: 'invalid' }] },
      { ...summaryWireResponse, settings: { ...summaryWireResponse.settings, lp_profit_calculation_method: 'invalid' } },
    ];

    for (const payload of invalidPayloads) {
      server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, () =>
        HttpResponse.json({ message: '', result: payload })));
      await expect(usePnlReportApi().fetchPnlSummary()).rejects.toThrow();
    }
  });

  it('should reject with the backend error message on a failed response', async () => {
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, () =>
      HttpResponse.json({ message: 'from_timestamp must be less than or equal to to_timestamp', result: null }, { status: 400 })));

    await expect(usePnlReportApi().fetchPnlSummary({
      fromTimestamp: 1767225599,
      toTimestamp: 1735689600,
    })).rejects.toThrow('from_timestamp must be less than or equal to to_timestamp');
  });

  it('should not send a summary request for an already cancelled period', async () => {
    const controller = new AbortController();
    controller.abort();
    const handler = vi.fn(() => HttpResponse.json({ message: '', result: summaryWireResponse }));
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, handler));

    await expect(usePnlReportApi().fetchPnlSummary({}, controller.signal)).rejects.toBe(controller.signal.reason);
    expect(handler).not.toHaveBeenCalled();
  });

  it('should forward the AbortSignal to api.post', async () => {
    const controller = new AbortController();
    const postSpy = vi.spyOn(api, 'post');

    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, () =>
      HttpResponse.json({ message: '', result: summaryWireResponse })));

    try {
      await usePnlReportApi().fetchPnlSummary({}, controller.signal);
      expect(postSpy).toHaveBeenCalledWith(
        '/history/events/pnl/summary',
        {},
        expect.objectContaining({
          signal: controller.signal,
          skipCamelCaseKeys: ['by_kind', 'export_counts'],
        }),
      );
    }
    finally {
      postSpy.mockRestore();
    }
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

  it('should give a directory export as long as a download, since the backend answers after writing the files', async () => {
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ files: [] });

    try {
      await usePnlReportApi().exportPnlReportToDirectory({ directoryPath: '/tmp/out', files: [PnlExportFile.SUMMARY] });
      expect(postSpy).toHaveBeenCalledExactlyOnceWith(
        '/history/events/pnl/export',
        expect.anything(),
        expect.objectContaining({ timeout: DOWNLOAD_TIMEOUT }),
      );
    }
    finally {
      postSpy.mockRestore();
    }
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
