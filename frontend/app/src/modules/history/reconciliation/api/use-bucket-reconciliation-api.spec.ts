import { server } from '@test/setup-files/server';
import { http, HttpResponse } from 'msw';
import { assert, describe, expect, it } from 'vitest';
import { useBucketReconciliationApi } from '@/modules/history/reconciliation/api/use-bucket-reconciliation-api';

const backendUrl = process.env.VITE_BACKEND_URL;
const ENDPOINT = `${backendUrl}/api/1/balances/historical/reconciliation`;

const COUNTS = { blocked: 0, mismatch: 1, not_compared: 0, pending: 0, reconciled: 2 };

function accountSummary(extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    counts: COUNTS,
    history_synced_to: 1_700_000_000,
    is_exchange: false,
    last_compared_at: 1_700_000_100,
    last_event_ts: 1_700_000_000_000,
    location: 'ethereum',
    location_label: '0xA',
    ...extra,
  };
}

function summaryBody(accounts: Record<string, unknown>[] = [accountSummary()]): { result: Record<string, unknown> } {
  return {
    result: {
      accounts,
      buckets_total: 3,
      processing: false,
      stale: false,
      totals: COUNTS,
    },
  };
}

describe('useBucketReconciliationApi', () => {
  it('should parse the account summary and keep a null observation null', async () => {
    server.use(http.get(ENDPOINT, () => HttpResponse.json(summaryBody([
      accountSummary({
        buckets: [{
          asset: 'ETH',
          check: null,
          derived_balance: null,
          issue_id: null,
          issue_kind: null,
          last_event_ts: null,
          observed_at: null,
          observed_balance: null,
          protocol: null,
          reasons: [],
          status: 'pending',
          stop: null,
        }, {
          asset: 'USDC',
          check: null,
          derived_balance: '1',
          issue_id: 42,
          issue_kind: 'invalid_event_amount',
          last_event_ts: 1_700_000_000_000,
          observed_at: null,
          observed_balance: null,
          protocol: null,
          reasons: [],
          status: 'blocked',
          stop: {
            derived_balance_before_event: '1',
            event_identifier: 99,
            event_timestamp: 1_700_000_000_000,
            group_identifier: 'group-1',
            negative_amount: '-0.5',
          },
        }],
        pagination: { limit: 50, offset: 0, total: 2 },
      }),
    ]))));

    const response = await useBucketReconciliationApi().fetchSummary();

    expect(response.accounts[0].locationLabel).toBe('0xA');
    expect(response.totals.mismatch).toBe(1);
    expect(response.accounts[0].historySyncedTo).toBe(1_700_000_000);
    expect(response.accounts[0].buckets?.[0].observedBalance).toBeNull();
    expect(response.accounts[0].buckets?.[0].derivedBalance).toBeNull();
    expect(response.accounts[0].buckets?.[0].issueKind).toBeNull();
    expect(response.accounts[0].buckets?.[1].issueId).toBe(42);
    expect(response.accounts[0].buckets?.[1].issueKind).toBe('invalid_event_amount');
  });

  it('should parse check accrued_interest when present or null', async () => {
    server.use(http.get(ENDPOINT, () => HttpResponse.json(summaryBody([
      accountSummary({
        buckets: [{
          accrues_interest: true,
          asset: 'eip155:1/erc20:0x0000000000000000000000000000000000000001',
          check: {
            accrued_interest: '5.25',
            compared_at: 1_700_000_100,
            delta: '0',
            derived_balance: '100',
            observed_at: 1_700_000_000,
            observed_balance: '105.25',
          },
          derived_balance: '100',
          issue_id: null,
          issue_kind: null,
          last_event_ts: 1_699_000_000_000,
          observed_at: 1_700_000_000,
          observed_balance: '105.25',
          protocol: null,
          reasons: [],
          status: 'reconciled',
          stop: null,
        }, {
          asset: 'DAI',
          check: {
            accrued_interest: null,
            compared_at: 1_700_000_100,
            delta: '0',
            derived_balance: '10',
            observed_at: 1_700_000_000,
            observed_balance: '10',
          },
          derived_balance: '10',
          issue_id: null,
          issue_kind: null,
          last_event_ts: 1_699_000_000_000,
          observed_at: 1_700_000_000,
          observed_balance: '10',
          protocol: null,
          reasons: [],
          status: 'reconciled',
          stop: null,
        }],
        pagination: { limit: 50, offset: 0, total: 2 },
      }),
    ]))));

    const response = await useBucketReconciliationApi().fetchSummary();

    expect(response.accounts[0].buckets?.[0].accruesInterest).toBe(true);
    expect(response.accounts[0].buckets?.[0].check?.accruedInterest?.toFixed()).toBe('5.25');
    expect(response.accounts[0].buckets?.[1].check?.accruedInterest).toBeNull();
  });

  it('should scope an account request with its location, label, statuses and page', async () => {
    let sent: URLSearchParams | undefined;
    server.use(http.get(ENDPOINT, ({ request }) => {
      sent = new URL(request.url).searchParams;
      return HttpResponse.json(summaryBody());
    }));

    const { account } = await useBucketReconciliationApi().fetchAccount({
      limit: 50,
      location: 'ethereum',
      locationLabel: '0xA',
      offset: 10,
      status: ['blocked', 'mismatch'],
    });

    expect(sent?.get('location')).toBe('ethereum');
    expect(sent?.get('location_label')).toBe('0xA');
    expect(sent?.get('status')).toBe('blocked,mismatch');
    expect(sent?.get('limit')).toBe('50');
    expect(sent?.get('offset')).toBe('10');
    assert(account);
    expect(account.isExchange).toBe(false);
  });

  it('should scope a null-label account with an empty location_label and match the null response', async () => {
    let sent: URLSearchParams | undefined;
    server.use(http.get(ENDPOINT, ({ request }) => {
      sent = new URL(request.url).searchParams;
      return HttpResponse.json(summaryBody([
        accountSummary({ location: 'aave', location_label: null }),
      ]));
    }));

    const { account } = await useBucketReconciliationApi().fetchAccount({
      location: 'aave',
      locationLabel: '',
    });

    expect(sent?.get('location')).toBe('aave');
    expect(sent?.has('location_label')).toBe(true);
    expect(sent?.get('location_label')).toBe('');
    assert(account);
    expect(account.locationLabel).toBeNull();
  });

  it('should preserve processing and stale flags even when the requested account is missing', async () => {
    server.use(http.get(ENDPOINT, () => HttpResponse.json({
      result: { ...summaryBody([]).result, processing: true, stale: true },
    })));

    const report = await useBucketReconciliationApi().fetchAccount({ location: 'ethereum', locationLabel: '0xA' });
    expect(report).toEqual({ account: undefined, processing: true, stale: true });
  });

  it('should forward the asset query filter for both summary and account requests', async () => {
    const sent: URLSearchParams[] = [];
    server.use(http.get(ENDPOINT, ({ request }) => {
      sent.push(new URL(request.url).searchParams);
      return HttpResponse.json(summaryBody());
    }));

    const { fetchAccount, fetchSummary } = useBucketReconciliationApi();
    await fetchSummary('USDC');
    await fetchAccount({ asset: 'USDC', location: 'ethereum', locationLabel: '0xA' });

    expect(sent[0]?.get('asset')).toBe('USDC');
    expect(sent[1]?.get('asset')).toBe('USDC');
    expect(sent[1]?.get('location')).toBe('ethereum');
    expect(sent[1]?.get('location_label')).toBe('0xA');
  });
});
