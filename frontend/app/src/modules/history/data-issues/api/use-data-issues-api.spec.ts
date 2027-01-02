import { server } from '@test/setup-files/server';
import { http, HttpResponse } from 'msw';
import { assert, describe, expect, it } from 'vitest';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';

const backendUrl = process.env.VITE_BACKEND_URL;
const LIST_URL = `${backendUrl}/api/1/data_issues`;
const HEALTH_URL = `${backendUrl}/api/1/data_issues/diagnostics/health`;
const DISMISS_URL = `${backendUrl}/api/1/data_issues/1/dismiss`;
const REOPEN_URL = `${backendUrl}/api/1/data_issues/1/reopen`;
const RESOLVE_URL = `${backendUrl}/api/1/data_issues/1/resolve_manually`;

function wireIssue(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    asset: 'ETH',
    auto_remediation_attempts: [],
    created_at: 1,
    event_identifier: 5,
    group_identifier: 'g-1',
    id: 1,
    kind: 'missing_cost_basis',
    location: 'ethereum',
    location_label: null,
    payload: {},
    protocol: null,
    resolved_at: null,
    severity: 'warning',
    state: 'open',
    suggested_actions: [],
    ts_end: 1000,
    ts_start: 1000,
    ...overrides,
  };
}

function listPayload(): { limit: number; offset: number } {
  return { limit: 10, offset: 0 };
}

describe('useDataIssuesApi request shape', () => {
  it('should encode report filters separately from the issue asset', async () => {
    let sent: URLSearchParams | undefined;
    server.use(http.get(LIST_URL, ({ request }) => {
      sent = new URL(request.url).searchParams;
      return HttpResponse.json({ message: '', result: { entries: [], entriesFound: 0, entriesLimit: -1 } });
    }));
    await useDataIssuesApi().listIssues({
      ...listPayload(),
      asset: 'BTC',
      pnlEventFilters: JSON.stringify({ asset: 'ETH', entryTypes: ['!evm event'], locationLabels: ['alice'] }),
      pnlReportScope: true,
    });
    expect(sent?.get('asset')).toBe('BTC');
    expect(JSON.parse(sent?.get('pnl_event_filters') ?? 'null')).toEqual({
      asset: 'ETH',
      entry_types: { behaviour: 'exclude', values: ['evm event'] },
      location_labels: ['alice'],
    });
  });

  it('should send no ordering params, which the endpoint orders server-side and rejects', async () => {
    let sent: URLSearchParams | undefined;
    server.use(http.get(LIST_URL, ({ request }) => {
      sent = new URL(request.url).searchParams;
      return HttpResponse.json({ message: '', result: { entries: [], entriesFound: 0, entriesLimit: -1, entriesTotal: 0 } });
    }));

    await useDataIssuesApi().listIssues({ ascending: [false], limit: 10, offset: 0, orderByAttributes: ['ts_start'] });

    expect(sent?.has('order_by_attributes')).toBe(false);
    expect(sent?.has('ascending')).toBe(false);
  });

  it('should forward unix-second timestamp bounds on the wire for two-sided and end-only queries', async () => {
    const capturedQueries: URLSearchParams[] = [];
    server.use(http.get(LIST_URL, ({ request }) => {
      capturedQueries.push(new URL(request.url).searchParams);
      return HttpResponse.json({ message: '', result: { entries: [], entriesFound: 0, entriesLimit: -1 } });
    }));

    await useDataIssuesApi().listIssues({
      fromTimestamp: 1672531200,
      limit: 10,
      offset: 0,
      toTimestamp: 1704067199,
    });
    await useDataIssuesApi().listIssues({
      kind: 'missing_price',
      limit: 10,
      offset: 0,
      toTimestamp: 1704067199,
    });

    expect(capturedQueries).toHaveLength(2);
    expect(capturedQueries[0]?.get('from_timestamp')).toBe('1672531200');
    expect(capturedQueries[0]?.get('to_timestamp')).toBe('1704067199');
    expect(capturedQueries[1]?.get('from_timestamp')).toBeNull();
    expect(capturedQueries[1]?.get('to_timestamp')).toBe('1704067199');
    expect(capturedQueries[1]?.get('kind')).toBe('missing_price');
  });

  it('should forward PnL report scope params in unix seconds on the wire', async () => {
    const capturedQueries: URLSearchParams[] = [];
    server.use(http.get(LIST_URL, ({ request }) => {
      capturedQueries.push(new URL(request.url).searchParams);
      return HttpResponse.json({ message: '', result: { entries: [], entriesFound: 0, entriesLimit: -1 } });
    }));

    await useDataIssuesApi().listIssues({
      limit: 10,
      offset: 0,
      pnlFromTimestamp: 1672531200,
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
    });
    await useDataIssuesApi().listIssues({
      kind: 'missing_price',
      limit: 10,
      offset: 0,
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
    });

    expect(capturedQueries).toHaveLength(2);
    expect(capturedQueries[0]?.get('pnl_report_scope')).toBe('true');
    expect(capturedQueries[0]?.get('pnl_from_timestamp')).toBe('1672531200');
    expect(capturedQueries[0]?.get('pnl_to_timestamp')).toBe('1704067199');
    expect(capturedQueries[1]?.get('pnl_report_scope')).toBe('true');
    expect(capturedQueries[1]?.get('pnl_from_timestamp')).toBeNull();
    expect(capturedQueries[1]?.get('pnl_to_timestamp')).toBe('1704067199');
    expect(capturedQueries[1]?.get('kind')).toBe('missing_price');
  });

  it('should preserve the report event count and affected events independently of issue pagination', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({
      message: '',
      result: {
        entries: [
          wireIssue({
            kind: 'missing_price',
            missing_price_impact: { affected_event_ids: [5, 6], affected_events_count: 7, direct: true },
          }),
          wireIssue({ asset: 'GLM', id: 2, kind: 'missing_price', price_asset: 'GNT' }),
        ],
        entries_found: 14,
        entries_limit: -1,
        num_unpriced_events: 9,
      },
    })));

    const result = await useDataIssuesApi().listIssues({ kind: 'missing_price', limit: 2, offset: 0, pnlReportScope: true });

    assert(result.ok);
    expect(result.value.found).toBe(14);
    expect(result.value.numUnpricedEvents).toBe(9);
    expect(result.value.data[1]).toMatchObject({ asset: 'GLM', priceAsset: 'GNT' });
    expect(result.value.data.map(row => row.missingPriceImpact)).toStrictEqual([
      { affectedEventIds: [5, 6], affectedEventsCount: 7, direct: true },
      undefined,
    ]);
  });

  it('should forward manual_only query parameter when filtering confirmed issues', async () => {
    let sent: URLSearchParams | undefined;
    server.use(http.get(LIST_URL, ({ request }) => {
      sent = new URL(request.url).searchParams;
      return HttpResponse.json({ message: '', result: { entries: [], entriesFound: 0, entriesLimit: -1 } });
    }));

    await useDataIssuesApi().listIssues({ limit: 10, manualOnly: true, offset: 0 });

    expect(sent?.get('manual_only')).toBe('true');
  });

  it('should send disposition and note when resolving manually', async () => {
    let receivedBody: unknown;
    server.use(http.patch(RESOLVE_URL, async ({ request }) => {
      receivedBody = await request.json();
      return HttpResponse.json({ message: '', result: wireIssue({ state: 'resolved' }) });
    }));

    const result = await useDataIssuesApi().resolveIssueManually(1, 'airdrop', 'confirm_zero_basis');

    assert(result.ok);
    expect(receivedBody).toEqual({ disposition: 'confirm_zero_basis', note: 'airdrop' });
  });

  it('should PATCH /reopen and parse the reopened issue', async () => {
    server.use(http.patch(REOPEN_URL, () => HttpResponse.json({ message: '', result: wireIssue({ state: 'open' }) })));

    const result = await useDataIssuesApi().reopenIssue(1);

    assert(result.ok);
    expect(result.value.state).toBe('open');
  });

  it('should GET /diagnostics/health and parse snake_case processing readiness fields', async () => {
    server.use(http.get(HEALTH_URL, () => HttpResponse.json({
      message: '',
      result: {
        feature_enabled: true,
        issues: { counts: [{ count: 2, kind: 'missing_price', state: 'open' }], open_total: 2 },
        pending_decoding: { total: 41, transactions_by_chain_id: { 1: 41 } },
        processing: {
          active: true,
          cost_basis_pending: true,
          cost_basis_stalled_reason: 'rate_limited',
          has_unprocessed_events: true,
          last_current_balance_detection_ts_s: null,
          last_processing_ts_s: null,
          last_remediation_ts_s: null,
          observed_at_ts_s: 1710000000,
          revision: '0:0',
          stale_from_ts_ms: 0,
        },
        status: 'unprocessed',
      },
    })));

    const result = await useDataIssuesApi().getAccountingHealth();

    assert(result.ok);
    expect(result.value).toStrictEqual({
      featureEnabled: true,
      issues: { counts: [{ count: 2, state: 'open' }], openTotal: 2 },
      pendingDecoding: { total: 41 },
      processing: {
        active: true,
        costBasisPending: true,
        costBasisStalledReason: 'rate_limited',
        hasUnprocessedEvents: true,
        lastProcessingTsS: null,
        staleFromTsMs: 0,
      },
      status: 'unprocessed',
    });
  });
});

describe('useDataIssuesApi error classification', () => {
  it('should classify a 404 as not-found', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({ message: 'gone', result: null }, { status: 404 })));

    const result = await useDataIssuesApi().listIssues(listPayload());

    assert(!result.ok);
    expect(result.error.type).toBe('not-found');
  });

  it('should classify a 400 as validation', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({ message: 'bad request', result: null }, { status: 400 })));

    const result = await useDataIssuesApi().listIssues(listPayload());

    assert(!result.ok);
    expect(result.error.type).toBe('validation');
  });

  it('should classify a 409 invalid transition as conflict', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({ message: 'invalid transition', result: null }, { status: 409 })));

    const result = await useDataIssuesApi().listIssues(listPayload());

    assert(!result.ok);
    expect(result.error.type).toBe('conflict');
  });

  it('should carry the backend message through to the error', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({ message: 'gone', result: null }, { status: 404 })));

    const result = await useDataIssuesApi().listIssues(listPayload());

    assert(!result.ok);
    expect(result.error.message).toContain('gone');
  });

  it('should classify a 409 invalid transition on a write action as conflict', async () => {
    server.use(http.patch(DISMISS_URL, () => HttpResponse.json({ message: 'already resolved', result: null }, { status: 409 })));

    const result = await useDataIssuesApi().dismissIssue(1);

    assert(!result.ok);
    expect(result.error.type).toBe('conflict');
  });

  it('should classify a 500 server error as network', async () => {
    server.use(http.get(LIST_URL, () => HttpResponse.json({ message: 'boom', result: null }, { status: 500 })));

    const result = await useDataIssuesApi().listIssues(listPayload());

    assert(!result.ok);
    expect(result.error.type).toBe('network');
  });
});
