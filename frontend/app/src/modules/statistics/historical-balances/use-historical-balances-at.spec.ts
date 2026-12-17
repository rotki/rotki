import type { HistoricalBalancesResponse } from '@/modules/history/balances/types';
import { bigNumberify } from '@rotki/common';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { type EffectScope, effectScope, type Ref, ref } from 'vue';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { historicalBalancesActivity } from '@/modules/history/balances/historical-balances.activity';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoryStore } from '@/modules/history/use-history-store';
import { ActivityStatus } from '@/modules/task-center/core/types';
import { useHistoricalBalancesAt } from './use-historical-balances-at';

const { activities, fetchHistoricalBalances, historyProcessing, syncCompleted } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    activities: ref<{ id: string; status: ActivityStatus }[]>([]),
    fetchHistoricalBalances: vi.fn<(timestamp: number) => Promise<HistoricalBalancesResponse>>(),
    historyProcessing: ref<boolean>(false),
    syncCompleted: ref<number>(0),
  };
});

vi.mock('@/modules/balances/api/use-historical-balances-api', () => ({
  useHistoricalBalancesApi: (): { fetchHistoricalBalances: typeof fetchHistoricalBalances } => ({ fetchHistoricalBalances }),
}));
vi.mock('@/modules/history/events/use-history-events-status', () => ({
  useHistoryEventsStatus: (): { processing: Ref<boolean> } => ({ processing: historyProcessing }),
}));
vi.mock('@/modules/shell/sync-progress/use-sync-completed', () => ({
  useSyncCompleted: (): { syncCompleted: Ref<number> } => ({ syncCompleted }),
}));
vi.mock('@/modules/task-center/use-task-orchestrator', () => ({
  useTaskOrchestrator: (): { activities: Ref<{ id: string; status: ActivityStatus }[]> } => ({ activities }),
}));

function response(asset: string, processingRequired = false): HistoricalBalancesResponse {
  return {
    entries: [{ amount: bigNumberify('1'), asset, location: 'ethereum', locationLabel: '0xA', protocol: null }],
    processingRequired,
  };
}

function deferred(): { promise: Promise<HistoricalBalancesResponse>; resolve: (value: HistoricalBalancesResponse) => void } {
  let resolve!: (value: HistoricalBalancesResponse) => void;
  const promise = new Promise<HistoricalBalancesResponse>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

let scope: EffectScope;

function create(timestamp: Ref<number>): ReturnType<typeof useHistoricalBalancesAt> {
  const state = scope.run(() => useHistoricalBalancesAt(timestamp));
  assert(state);
  return state;
}

describe('useHistoricalBalancesAt', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    scope = effectScope();
    set(activities, []);
    set(historyProcessing, false);
    set(syncCompleted, 0);
    fetchHistoricalBalances.mockReset().mockResolvedValue(response('ETH'));
  });

  afterEach(() => scope.stop());

  it('should load the balances at the timestamp, grouped by asset', async () => {
    const { groups, loading, processingRequired } = create(ref<number>(100));

    expect(get(loading)).toBe(true);
    await flushPromises();

    expect(fetchHistoricalBalances).toHaveBeenCalledExactlyOnceWith(100);
    expect(get(loading)).toBe(false);
    expect(get(groups).map(({ asset }) => asset)).toEqual(['ETH']);
    expect(get(processingRequired)).toBe(false);
  });

  it('should report provisional rows when balances exist alongside unprocessed events', async () => {
    fetchHistoricalBalances.mockResolvedValue(response('ETH', true));
    const { empty, processingRequired, provisional, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();

    expect(get(processingRequired)).toBe(true);
    expect(get(provisional)).toBe(true);
    expect(get(waitingForProcessing)).toBe(false);
    expect(get(empty)).toBe(false);
  });

  it('should report waiting for processing instead of empty when no rows exist and events are unprocessed', async () => {
    fetchHistoricalBalances.mockResolvedValue({ entries: [], processingRequired: true });
    const { empty, processingRequired, provisional, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();

    expect(get(processingRequired)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);
    expect(get(provisional)).toBe(false);
    expect(get(empty)).toBe(false);
  });

  it('should keep waiting for processing while reloading an unprocessed empty day', async () => {
    fetchHistoricalBalances.mockResolvedValueOnce({ entries: [], processingRequired: true });
    const { empty, loading, refresh, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();

    const next = deferred();
    fetchHistoricalBalances.mockReturnValueOnce(next.promise);
    const pending = refresh();
    expect(get(loading)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);
    expect(get(empty)).toBe(false);

    next.resolve({ entries: [], processingRequired: false });
    await pending;
    expect(get(waitingForProcessing)).toBe(false);
    expect(get(empty)).toBe(true);
  });

  it('should reload when the timestamp changes', async () => {
    const timestamp = ref<number>(100);
    create(timestamp);
    await flushPromises();

    set(timestamp, 200);
    await flushPromises();

    expect(fetchHistoricalBalances).toHaveBeenLastCalledWith(200);
  });

  it('should reload when a history sync settles', async () => {
    create(ref<number>(100));
    await flushPromises();

    set(syncCompleted, 1);
    await flushPromises();

    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);
  });

  it('should reload when the backend finishes processing events into balances', async () => {
    create(ref<number>(100));
    await flushPromises();

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();

    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);
  });

  it('should reload once when processing advances to cost basis', async () => {
    create(ref<number>(100));
    await flushPromises();
    const store = useHistoricalBalanceProcessingStore();

    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.BALANCES, { current: 5, total: 10 });
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(1);

    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.COST_BASIS, { current: 1, total: 10 });
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);

    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.COST_BASIS, { current: 2, total: 10 });
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);
  });

  it('should drop a load that a newer one overtook', async () => {
    const slow = deferred();
    fetchHistoricalBalances.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(response('DAI'));
    const timestamp = ref<number>(100);
    const { groups } = create(timestamp);

    set(timestamp, 200);
    await flushPromises();
    slow.resolve(response('ETH'));
    await flushPromises();

    expect(get(groups).map(({ asset }) => asset)).toEqual(['DAI']);
  });

  it('should keep the loaded timestamp on the shown balances until the next date arrives', async () => {
    const next = deferred();
    const timestamp = ref<number>(100);
    const { groups, loadedAt } = create(timestamp);
    await flushPromises();

    fetchHistoricalBalances.mockReturnValueOnce(next.promise);
    set(timestamp, 200);
    await flushPromises();
    expect(get(loadedAt)).toBe(100);
    expect(get(groups).map(({ asset }) => asset)).toEqual(['ETH']);

    next.resolve(response('DAI'));
    await flushPromises();
    expect(get(loadedAt)).toBe(200);
    expect(get(groups).map(({ asset }) => asset)).toEqual(['DAI']);
  });

  it('should show a failure and clear the previous date\'s balances', async () => {
    const timestamp = ref<number>(100);
    const { empty, error, groups, provisional, waitingForProcessing } = create(timestamp);
    await flushPromises();

    fetchHistoricalBalances.mockRejectedValueOnce(new Error('backend down'));
    set(timestamp, 200);
    await flushPromises();

    expect(get(error)).toBe('backend down');
    expect(get(groups)).toEqual([]);
    expect(get(empty)).toBe(false);
    expect(get(waitingForProcessing)).toBe(false);
    expect(get(provisional)).toBe(false);
  });

  it('should call a processed date with no holdings empty', async () => {
    fetchHistoricalBalances.mockResolvedValue({ entries: [], processingRequired: false });
    const { empty, provisional, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();

    expect(get(empty)).toBe(true);
    expect(get(waitingForProcessing)).toBe(false);
    expect(get(provisional)).toBe(false);
  });

  it('should treat active history sync or post-processing as waiting when no rows exist and provisional when rows exist', async () => {
    fetchHistoricalBalances.mockResolvedValue({ entries: [], processingRequired: false });
    const { empty, needsProcessing, provisional, syncing, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();
    expect(get(empty)).toBe(true);

    set(historyProcessing, true);
    expect(get(syncing)).toBe(true);
    expect(get(needsProcessing)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);
    expect(get(empty)).toBe(false);

    set(historyProcessing, false);
    useHistoryStore().setPostProcessing(true);
    expect(get(syncing)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);

    fetchHistoricalBalances.mockResolvedValue(response('ETH', false));
    set(syncCompleted, 1);
    await flushPromises();
    expect(get(provisional)).toBe(true);
    expect(get(waitingForProcessing)).toBe(false);

    useHistoryStore().setPostProcessing(false);
    await flushPromises();
    expect(get(syncing)).toBe(false);
    expect(get(needsProcessing)).toBe(false);
    expect(get(provisional)).toBe(false);
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(3);
  });

  it('should refresh once when syncCompleted and syncing settle together and still refresh when syncing ends mid-load', async () => {
    set(historyProcessing, true);
    const { loading } = create(ref<number>(100));
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(1);

    set(historyProcessing, false);
    set(syncCompleted, 1);
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);

    const inFlight = deferred();
    set(historyProcessing, true);
    fetchHistoricalBalances.mockReturnValueOnce(inFlight.promise).mockResolvedValueOnce(response('DAI', false));
    set(syncCompleted, 2);
    await flushPromises();
    expect(get(loading)).toBe(true);
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(3);

    set(historyProcessing, false);
    await flushPromises();
    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(4);

    inFlight.resolve(response('ETH', false));
    await flushPromises();
    expect(get(loading)).toBe(false);
  });

  it('should treat an active historical balance activity or running store flag as running until settled or in cost basis', async () => {
    fetchHistoricalBalances.mockResolvedValue({ entries: [], processingRequired: false });
    const { empty, needsProcessing, provisional, running, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();
    expect(get(empty)).toBe(true);

    set(activities, [{ id: historicalBalancesActivity.id(), status: ActivityStatus.RUNNING }]);
    expect(get(running)).toBe(true);
    expect(get(needsProcessing)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);
    expect(get(empty)).toBe(false);

    set(activities, [{ id: historicalBalancesActivity.id(), status: ActivityStatus.COMPLETE }]);
    expect(get(running)).toBe(false);
    expect(get(empty)).toBe(true);

    const store = useHistoricalBalanceProcessingStore();
    store.notifyHistoricalBalanceProcessingStarted();
    expect(get(running)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);

    fetchHistoricalBalances.mockResolvedValueOnce(response('ETH', false));
    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.COST_BASIS, { current: 1, total: 10 });
    await flushPromises();
    expect(get(running)).toBe(false);
    expect(get(needsProcessing)).toBe(false);
    expect(get(provisional)).toBe(false);
    expect(get(waitingForProcessing)).toBe(false);
  });

  it('should reload on history edits and trust backend staleness per date', async () => {
    fetchHistoricalBalances
      .mockResolvedValueOnce({ entries: [], processingRequired: false })
      .mockResolvedValueOnce({ entries: [], processingRequired: false, stale: true });
    const historyStore = useHistoryStore();
    const { empty, needsProcessing, running, waitingForProcessing } = create(ref<number>(100));
    await flushPromises();

    expect(get(empty)).toBe(true);
    expect(get(needsProcessing)).toBe(false);

    historyStore.signalEventsModified();
    await flushPromises();

    expect(fetchHistoricalBalances).toHaveBeenCalledTimes(2);
    expect(get(running)).toBe(false);
    expect(get(needsProcessing)).toBe(true);
    expect(get(waitingForProcessing)).toBe(true);
    expect(get(empty)).toBe(false);
  });

  it('should keep an unaffected date empty and clear staleness after completion even while edits remain unacknowledged', async () => {
    const historyStore = useHistoryStore();
    historyStore.signalEventsModified();
    fetchHistoricalBalances
      .mockResolvedValueOnce({ entries: [], processingRequired: false })
      .mockResolvedValueOnce({ entries: [], processingRequired: false, stale: true })
      .mockResolvedValueOnce(response('ETH'));
    const timestamp = ref<number>(50);
    const { empty, needsProcessing, provisional } = create(timestamp);
    await flushPromises();

    expect(historyStore.hasUnprocessedModifications).toBe(true);
    expect(get(needsProcessing)).toBe(false);
    expect(get(empty)).toBe(true);

    set(timestamp, 200);
    await flushPromises();
    expect(get(needsProcessing)).toBe(true);
    expect(get(empty)).toBe(false);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();
    expect(historyStore.hasUnprocessedModifications).toBe(true);
    expect(get(needsProcessing)).toBe(false);
    expect(get(provisional)).toBe(false);
    expect(get(empty)).toBe(false);
  });
});
