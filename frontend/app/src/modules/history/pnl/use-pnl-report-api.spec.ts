import { server } from '@test/setup-files/server';
import { type DefaultBodyType, http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { api } from '@/modules/core/api/rotki-api';
import { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { AccountingTreatment } from '@/modules/settings/types/accounting';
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
  it('should post snake_case filters, parse BigNumbers, and preserve snake_case enum keys in byKind', async () => {
    const capturedBodies: DefaultBodyType[] = [];
    server.use(http.post(`${backendUrl}/api/1/history/events/pnl/summary`, async ({ request }) => {
      capturedBodies.push(await request.json());
      return HttpResponse.json({ message: '', result: summaryWireResponse });
    }));

    const result = await usePnlReportApi().fetchPnlSummary({
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });
    await usePnlReportApi().fetchPnlSummary();

    expect(capturedBodies).toEqual([
      { from_timestamp: 1735689600, to_timestamp: 1767225599 },
      {},
    ]);
    expect(result.profitCurrency).toBe('USD');
    expect(result.method).toBe(CostBasisMethod.FIFO);
    expect(result.rulesAttributionComplete).toBe(true);
    expect(result.appliedRules[0].pnlImpact.toString()).toBe('320.567890123456789');
    expect(result.appliedRules[1].accountingTreatment).toBe(AccountingTreatment.LIQUIDITY_POOL);
    expect(result.settings.lpProfitCalculationMethod).toBe(LiquidityPoolProfitCalculationMethod.HYBRID);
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
          skipCamelCaseKeys: ['by_kind'],
        }),
      );
    }
    finally {
      postSpy.mockRestore();
    }
  });
});
