import { server } from '@test/setup-files/server';
import { type DefaultBodyType, http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { api } from '@/modules/core/api/rotki-api';
import { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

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
    rules_and_settings: 19,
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
    main_currency: 'USD',
    negative_balance_dust_threshold: '0.0001',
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

describe('usePnlReportApi', () => {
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
    expect(result.rulesAttributionComplete).toBe(true);
    expect(result.settings.negativeBalanceDustThreshold.toString()).toBe('0.0001');
    expect(result.insights.netFeePnl.toString()).toBe('-5.25');
    expect(result.totals.totalPnl.toString()).toBe('315.25');
    expect(result.health.openDataIssues.byKind).toEqual({
      negative_balance: 1,
      unmatched_bridge: 2,
    });
    expect(result.exportCounts).toEqual({
      acquisitions_and_transfers: 4,
      lot_disposals: 2,
      pnl_events: 2,
      rules_and_settings: 19,
      summary: 5,
    });
  });

  it('should post an empty object when called with no filter', async () => {
    let capturedBody: DefaultBodyType = null;
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, async ({ request }) => {
      capturedBody = await request.json();
      return HttpResponse.json({ message: '', result: summaryWireResponse });
    }));

    const result = await usePnlReportApi().fetchPnlSummary();

    expect(capturedBody).toEqual({});
    expect(result.totals.numEvents).toBe(2);
  });

  it('should reject with the backend error message on a failed response', async () => {
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, () =>
      HttpResponse.json({ message: 'from_timestamp must be less than or equal to to_timestamp', result: null }, { status: 400 })));

    await expect(usePnlReportApi().fetchPnlSummary({
      fromTimestamp: 1767225599,
      toTimestamp: 1735689600,
    })).rejects.toThrow('from_timestamp must be less than or equal to to_timestamp');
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
});
