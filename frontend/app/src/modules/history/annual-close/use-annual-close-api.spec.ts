import { makeAdjustedClose, makeAnnualDetail, makeAnnualInputs, makeAnnualSummary, makeKusama, makeKusamaExtrinsic, makePayment } from '@test/fixtures/annual-close';
import { server } from '@test/setup-files/server';
import { withSetup } from '@test/utils/with-setup';
import { get } from '@vueuse/shared';
import { http, HttpResponse } from 'msw';
import { createPinia, setActivePinia } from 'pinia';
import { isErr } from 'plainfp/result';
import { hasTag } from 'plainfp/tagged';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { TASKS_TIMEOUT } from '@/modules/core/api/constants';
import { api as client } from '@/modules/core/api/rotki-api';
import { snakeCaseTransformer } from '@/modules/core/api/transformers';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { useTaskHandler } from '@/modules/core/tasks/use-task-handler';
import { useTaskStore } from '@/modules/core/tasks/use-task-store';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';
import { useAnnualCloseApi } from './use-annual-close-api';

vi.mock('@/modules/core/common/file/download', () => ({
  downloadFileByBlob: vi.fn<typeof downloadFileByBlob>(),
}));

const endpoint = `${process.env.VITE_BACKEND_URL}/api/1/annual-close`;

async function expectPrivateFailure(): Promise<void> {
  const { snapshot } = useTaskOrchestrator();
  await vi.waitFor(() => {
    expect(snapshot().map(activity => activity.reason)).toEqual(['history.annual_close.calculation_failed']);
  });
}

describe('annual close API', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, annualCloseEnabled: true });
    useSessionAuthStore().logged = true;
  });

  it('should delete only the requested draft', async () => {
    const bodies: unknown[] = [];
    server.use(http.delete(endpoint, async ({ request }) => {
      bodies.push(await request.json());
      return HttpResponse.json({ message: '', result: true });
    }));
    const { result } = withSetup(() => useAnnualCloseApi());
    await result.deleteDraft(12);
    expect(bodies).toEqual([{ identifier: 12 }]);
  });

  it('should list summaries and load the identified revision without recasing asset identifiers or event references', async () => {
    const inputs = makeAnnualInputs();
    inputs.payments = [{ ...makePayment(), sourceDigest: 'a'.repeat(64) }];
    const detail = makeAnnualDetail({ inputs, policy: 'lower_of_cost' });
    detail.report.journal[0].canOverride = false;
    detail.report.journal[0].canPrice = true;
    detail.report.journal[0].source = { asset: 'ETH', location: 'ethereum', locationLabel: null, protocol: 'spark' };
    detail.report.journal[0].destination = { asset: 'legacy_eth', location: 'base', locationLabel: ' Example wallet ', protocol: null };
    detail.report.journal[0].matchedRef = 'event_124';
    detail.report.pools[0].canPrice = false;
    const queries: string[] = [];
    server.use(http.get(endpoint, ({ request }) => {
      const url = new URL(request.url);
      queries.push(url.search);
      const result = url.search ? detail : [makeAnnualSummary()];
      return HttpResponse.json({ result: snakeCaseTransformer(result), message: '' });
    }));

    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.list()).toEqual([makeAnnualSummary()]);
    expect(await api.load(12)).toEqual(detail);
    expect(queries).toEqual(['', '?identifier=12']);
  });

  it('should submit the adjusted opening with its parent and parse the independent opening and same-year reports', async () => {
    let body: unknown;
    const detail = makeAdjustedClose();
    detail.inputs.compareTo = 10;
    detail.report.comparison = { changedCategories: 0, changedPools: 0, firstChange: null, revisionId: 10, totalPnl: '0' };
    server.use(
      http.get(endpoint, () => HttpResponse.json({ result: snakeCaseTransformer(detail), message: '' })),
      http.put(endpoint, async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ result: { task_id: 74 }, message: '' });
      }),
    );
    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.load(12)).toStrictEqual(detail);
    const { handleResult } = useTaskHandler();
    const result = api.calculate(detail.inputs);
    await vi.waitFor(() => expect(useTaskStore().taskById[74]).toBeDefined());
    handleResult({ result: detail, message: '' }, 74);
    expect(await result).toEqual(detail);
    expect(body).toEqual({
      allow_opening_rounding: true,
      async_query: true,
      compare_to: 10,
      costs_csv: detail.inputs.costsCsv,
      opening_change_reason: detail.inputs.openingChangeReason,
      parent_id: 7,
      positions_csv: detail.inputs.positionsCsv,
      year: 2025,
    });
  });

  it('should submit only the receipt override and load the signed journal evidence from the frozen result', async () => {
    const override = { reason: 'Correct receipt balance', ref: 'event_123', treatment: 'receipt_units' as const };
    const detail = makeAnnualDetail({ inputs: { overrides: [override], year: 2025 } });
    detail.report.journal[0] = {
      ...detail.report.journal[0],
      asset: 'share_token',
      category: 'receipt_units',
      receiptDelta: '-2.025000000000000001',
      receiptProtocol: 'example-pool',
      receiptUnderlying: 'test_underlying',
      source: { asset: 'share_token', location: 'ethereum', locationLabel: ' Synthetic wallet ' },
      treatment: 'receipt_units',
    };
    let body: unknown;
    server.use(
      http.get(endpoint, () => HttpResponse.json({ result: snakeCaseTransformer(detail), message: '' })),
      http.put(endpoint, async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ result: { task_id: 75 }, message: '' });
      }),
    );
    const { result: api } = withSetup(useAnnualCloseApi);
    const { handleResult } = useTaskHandler();
    const calculation = api.calculate(detail.inputs);
    await vi.waitFor(() => expect(useTaskStore().taskById[75]).toBeDefined());
    handleResult({ result: detail, message: '' }, 75);
    expect(await calculation).toStrictEqual(detail);
    expect(body).toEqual({ async_query: true, overrides: [override], year: 2025 });
    expect(await api.load(12)).toStrictEqual(detail);
  });

  it('should load a frozen comparison and optional movement, pool and receipt values with full precision', async () => {
    const detail = makeAnnualDetail({ inputs: { compareTo: 7, year: 2025 }, issueCount: 1 });
    detail.report.comparison = {
      changedCategories: 1,
      changedPools: 1,
      changedPositions: 1,
      changes: [
        { amount: '0', carry: '0', change: 'updated', cost: '0', eventPnl: '17', kind: 'asset', loss: '0', name: 'ETH', outstanding: '0', reversal: '0' },
        { change: 'removed', kind: 'category', name: 'protocol_yield', pnl: '-0.000000000000000003' },
      ],
      firstChange: 'event_123:yield',
      mappings: [{ after: 'WETH', asset: 'WETH', before: 'ETH' }],
      settlements: [{
        afterAmount: '2300',
        afterCurrency: 'USD',
        afterDate: '2024-03-03',
        afterFeeBooked: true,
        afterSettlementEur: '2000',
        beforeAmount: '2000',
        beforeCurrency: 'EUR',
        beforeDate: '2024-01-01',
        beforeFeeBooked: false,
        beforeSettlementEur: '2000',
        ref: 'event_123',
      }],
      positions: [{
        address: 'Example wallet',
        afterAmount: '2',
        afterReceiptAmount: '',
        afterReceiptAsset: 'a_eth',
        asset: 'legacy_eth',
        beforeAmount: '2',
        beforeReceiptAmount: '2.000000000000000003',
        beforeReceiptAsset: 'a_eth',
        location: 'ethereum',
        pool: 'ETH',
        protocol: 'aave-v3',
      }],
      revisionId: 7,
      totalPnl: '-0.000000000000000003',
    };
    detail.report.issues = [{ blocking: false, message: 'Unexplained movement', ref: 'event_123', valueEur: '1.000000000000000009' }];
    detail.report.pools[0].outstanding = '0.000000000000000007';
    detail.report.positions[0].receiptAsset = 'a_eth';
    detail.report.positions[0].receiptAmount = '';
    server.use(http.get(endpoint, () => HttpResponse.json({ result: snakeCaseTransformer(detail), message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.load(12)).toEqual(detail);
  });

  it('should parse annual reset in both saved summaries and the original inputs of a loaded revision', async () => {
    const summary = makeAnnualSummary({ policy: 'annual_reset' });
    const detail = makeAnnualDetail({ ...summary, inputs: { policy: 'annual_reset', threshold: '0.0250', year: 2025 } });
    server.use(http.get(endpoint, ({ request }) => {
      const result = new URL(request.url).search ? detail : [summary];
      return HttpResponse.json({ result: snakeCaseTransformer(result), message: '' });
    }));
    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.list()).toEqual([summary]);
    expect(await api.load(12)).toEqual(detail);
  });

  it('should load indexed transfers and fees in saved order and preserve spaces around receipt references and addresses', async () => {
    const inputs = {
      kusama: [makeKusama(), makeKusamaExtrinsic(), makeKusamaExtrinsic({ kind: 'fee' })],
      payments: [makePayment({ address: '  Example wallet ', ref: ' event_123  ' })],
      year: 2025,
    };
    const detail = makeAnnualDetail({ inputs });
    server.use(http.get(endpoint, () => HttpResponse.json({ result: snakeCaseTransformer(detail), message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    expect((await api.load(12)).inputs).toStrictEqual(inputs);
  });

  it('should send an async calculation with snake_case wire keys and parse the completed task as a new detail', async () => {
    let body: unknown;
    server.use(http.put(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: { task_id: 98 }, message: '' });
    }));

    const { result: api } = withSetup(useAnnualCloseApi);
    const { handleResult } = useTaskHandler();
    const inputs = {
      ...makeAnnualInputs(),
      allowOpeningRounding: true,
      compareTo: 7,
      kusama: [makeKusama(), makeKusamaExtrinsic()],
      overridesCsv: 'ref,treatment,reason\r\nevent_456,grant,"Program, year 1"\r\n',
      payments: [makePayment({ address: ' Example wallet  ', ref: ' event_999 ' })],
      pricesCsv: 'asset,timestamp,price,reason\nETH,1735689600,19,Quote',
      principalProtocols: ['spark', 'aave-v3'],
    };
    const result = api.calculate({
      ...inputs,
      kusamaAddress: 'Temporary filter',
      kusamaFiles: [{ csv: 'temporary activity', kind: 'relay' }],
      paymentColumn: 'Temporary column',
      paymentsCsv: 'temporary payments',
    });
    await vi.waitFor(() => expect(useTaskStore().taskById[98]).toBeDefined());
    expect(get(api.calculating)).toBe(true);
    const detail = makeAnnualDetail({ inputs, policy: 'lower_of_cost' });
    handleResult({ result: detail, message: '' }, 98);
    expect(await result).toEqual(detail);
    expect(body).toEqual({
      adjustments_csv: inputs.adjustmentsCsv,
      allow_opening_rounding: true,
      async_query: true,
      compare_to: 7,
      costs_csv: inputs.costsCsv,
      kusama: [makeKusama(), {
        address: 'Example KSM account',
        amount: '0.010000000001',
        extrinsic_index: '120-3',
        kind: 'send',
        network: 'relay',
        reference: `0x${'a'.repeat(64)}`,
        timestamp: 1741305602,
      }],
      mappings: [{ asset: 'legacy_eth', pool: 'ETH' }],
      notes: inputs.notes,
      overrides: inputs.overrides,
      overrides_csv: inputs.overridesCsv,
      payments: [{ address: ' Example wallet  ', amount: '2.000000000000000001', asset: 'legacy_eth', location: 'ethereum', ref: ' event_999 ', timestamp: 1741305601, tx_hash: '0x1234' }],
      policy: 'lower_of_cost',
      positions_csv: inputs.positionsCsv,
      prices: [{ asset: 'ETH', price: '19.000000000000000012', reason: 'Closing quote', timestamp: 1767225600 }],
      prices_csv: inputs.pricesCsv,
      principal_protocols: ['spark', 'aave-v3'],
      rules: inputs.rules,
      same_pool_swap: 'market',
      settlements: [{ amount: '17.00000000000000002', booked_eur: '16.45', currency: 'USD', date: '2025-01-03', fee_booked: true, invoice: 'INV-9', ref: 'fee_321' }],
      threshold: '0.0500',
      year: 2025,
    });
  });

  it.each(['before', 'after'])('should keep a running calculation and its result when cancellation is requested %s task ID assignment', async (when) => {
    const remove = vi.fn(() => HttpResponse.json({ result: null, message: 'Already committing' }, { status: 409 }));
    server.use(
      http.put(endpoint, () => HttpResponse.json({ result: { task_id: 75 }, message: '' })),
      http.delete(`${process.env.VITE_BACKEND_URL}/api/1/tasks/75`, remove),
    );
    const { result: api } = withSetup(useAnnualCloseApi);
    const { cancel, snapshot } = useTaskOrchestrator();
    const { handleResult } = useTaskHandler();
    const detail = makeAnnualDetail();
    const result = api.calculate({ year: detail.year });
    await vi.waitUntil(() => !!useTaskStore().taskById[75] === (when === 'after'));
    expect(!!useTaskStore().taskById[75]).toBe(when === 'after');
    const [activity] = snapshot();
    const attempt = cancel(activity.id);
    const active = get(api.calculating);
    await vi.waitFor(() => expect(useTaskStore().taskById[75]).toBeDefined());
    handleResult({ result: detail, message: '' }, 75);

    expect(await result).toEqual(detail);
    expect(activity.cancellable).toBe(false);
    assert(isErr(attempt));
    expect(hasTag(attempt.error, 'NotCancellable')).toBe(true);
    expect(active).toBe(true);
    expect(remove).not.toHaveBeenCalled();
  });

  it('should preserve the calculation failure message and settle a cancellation reported by the task handler without an error', async () => {
    server.use(http.put(endpoint, () => HttpResponse.json({ result: { task_id: 47 }, message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    const { handleResult } = useTaskHandler();
    const failed = api.calculate({ year: 2025 });
    await vi.waitUntil(() => !!useTaskStore().taskById[47]);
    handleResult({ result: null, message: 'Unknown opening asset' }, 47);
    await expect(failed).rejects.toThrow('Unknown opening asset');
    await expectPrivateFailure();

    const cancelled = api.calculate({ year: 2025 });
    await vi.waitUntil(() => !!useTaskStore().taskById[47]);
    handleResult({ result: null, message: 'task_cancelled_by_user' }, 47);
    await expect(cancelled).resolves.toBeUndefined();
  });

  it('should keep submission failures with the form and out of the global task reason', async () => {
    const message = 'Unknown opening position in synthetic wallet';
    server.use(http.put(endpoint, () => HttpResponse.json({ result: null, message })));
    const { result: api } = withSetup(useAnnualCloseApi);
    await expect(api.calculate({ year: 2025 })).rejects.toThrow(message);
    await expectPrivateFailure();
  });

  it('should preserve field validation failures for the form without publishing them to the task dock', async () => {
    server.use(http.put(endpoint, () => HttpResponse.json({ result: { task_id: 48 }, message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    const failed = api.calculate({ year: 2025 });
    await vi.waitUntil(() => !!useTaskStore().taskById[48]);
    const error = new ApiValidationError('{"prices_csv":["Unknown asset in synthetic wallet"]}');
    useTaskHandler().handleResult({ error, message: error.message, result: null }, 48);
    await expect(failed).rejects.toBe(error);
    await expectPrivateFailure();
  });

  it('should redact result parsing errors from the task while preserving details for the form', async () => {
    server.use(http.put(endpoint, () => HttpResponse.json({ result: { task_id: 49 }, message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    const failed = api.calculate({ year: 2025 });
    await vi.waitUntil(() => !!useTaskStore().taskById[49]);
    useTaskHandler().handleResult({ result: { ...makeAnnualDetail(), report: {} }, message: '' }, 49);
    await expect(failed).rejects.toThrow('eventPnl');
    await expectPrivateFailure();
  });

  it('should recover a committed approval after a timeout without resubmitting', async () => {
    const approved = makeAnnualDetail({ approved: true });
    const post = vi.spyOn(client, 'post').mockRejectedValueOnce(new DOMException('Timed out', 'TimeoutError'));
    server.use(http.get(endpoint, () => HttpResponse.json({ result: snakeCaseTransformer(approved), message: '' })));
    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.approve(12)).toEqual(approved);
    expect(post).toHaveBeenCalledExactlyOnceWith('/annual-close', { identifier: 12 }, { timeout: TASKS_TIMEOUT });
    post.mockRestore();
  });

  it('should approve only the selected integer identifier and download its frozen ZIP', async () => {
    let approval: unknown;
    const approved = makeAnnualDetail({ approved: true });
    server.use(
      http.post(endpoint, async ({ request }) => {
        approval = await request.json();
        return HttpResponse.json({ result: snakeCaseTransformer(approved), message: '' });
      }),
      http.get(`${endpoint}/12/export`, () => new HttpResponse('synthetic archive', { headers: { 'Content-Type': 'application/zip' } })),
    );
    const { result: api } = withSetup(useAnnualCloseApi);
    expect(await api.approve(12)).toEqual(approved);
    expect(approval).toEqual({ identifier: 12 });
    await api.download(approved);
    expect(downloadFileByBlob).toHaveBeenCalledExactlyOnceWith(expect.any(Blob), 'rotki_annual_close_2025_12.zip');
    expect(await vi.mocked(downloadFileByBlob).mock.calls[0][0].text()).toBe('synthetic archive');
  });

  it.each(['privacy', 'disable', 'logout', 'unmount'])('should discard an in-flight ZIP after %s even if access returns', async (change) => {
    const { result: api, wrapper } = withSetup(useAnnualCloseApi);
    const repo = useSettingsRepo();
    const auth = useSessionAuthStore();
    const request = vi.fn<() => void>();
    server.use(http.get(`${endpoint}/12/export`, () => {
      request();
      if (change === 'privacy') {
        repo.updateFrontend({ scrambleData: true });
        repo.updateFrontend({ scrambleData: false });
      }
      else if (change === 'disable') {
        repo.updateAccounting({ ...repo.accounting, annualCloseEnabled: false });
        repo.updateAccounting({ ...repo.accounting, annualCloseEnabled: true });
      }
      else if (change === 'logout') {
        auth.logged = false;
        auth.logged = true;
      }
      else {
        wrapper.unmount();
      }
      return new HttpResponse('private archive', { headers: { 'Content-Type': 'application/zip' } });
    }));
    await api.download(makeAnnualSummary());
    expect(request).toHaveBeenCalledOnce();
    expect(downloadFileByBlob).not.toHaveBeenCalled();
  });

  it('should reject incomplete reports and expose backend failures including failed downloads', async () => {
    server.use(
      http.get(endpoint, () => HttpResponse.json({ result: { ...snakeCaseTransformer(makeAnnualDetail()), report: {} }, message: '' })),
      http.post(endpoint, () => HttpResponse.json({ result: null, message: 'Already approved' })),
      http.get(`${endpoint}/12/export`, () => HttpResponse.json({ result: null, message: 'Missing revision' })),
    );
    const { result: api } = withSetup(useAnnualCloseApi);
    await expect(api.load(12)).rejects.toThrow('eventPnl');
    await expect(api.approve(12)).rejects.toThrow('Already approved');
    await expect(api.download(makeAnnualSummary())).rejects.toThrow('Missing revision');
    expect(downloadFileByBlob).not.toHaveBeenCalled();
  });
});
