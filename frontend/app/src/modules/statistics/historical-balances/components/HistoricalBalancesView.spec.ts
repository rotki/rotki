import { bigNumberify } from '@rotki/common';
import { type DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { type MaybeRefOrGetter, toValue } from 'vue';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import HistoricalBalancesAsOf from '@/modules/statistics/historical-balances/components/HistoricalBalancesAsOf.vue';
import HistoricalBalancesTable from '@/modules/statistics/historical-balances/components/HistoricalBalancesTable.vue';
import HistoricalBalancesView from '@/modules/statistics/historical-balances/components/HistoricalBalancesView.vue';
import HistoricalBalancesWaitingState from '@/modules/statistics/historical-balances/components/HistoricalBalancesWaitingState.vue';
import { createRuiPlugin } from '@/plugins/rui';

const {
  blockedReason,
  empty,
  error,
  exportBusy,
  exportCsv,
  exportProcessingRequired,
  filtered,
  groups,
  loadedAt,
  loading,
  needsProcessing,
  processingRequired,
  provisional,
  refresh,
  restamp,
  rows,
  running,
  syncing,
  timestamp,
  triggerProcessing,
  valuedAt,
  valuedIsToday,
  waitingForProcessing,
} = await vi.hoisted(async () => {
  const { computed, ref } = await import('vue');
  const { get: unwrap } = await import('@vueuse/shared');
  const valuedAt: { current?: MaybeRefOrGetter<number> } = {};
  const valuedIsToday: { current?: MaybeRefOrGetter<boolean> } = {};
  const exportBusy: { current?: MaybeRefOrGetter<boolean> } = {};
  const exportProcessingRequired: { current?: MaybeRefOrGetter<boolean> } = {};
  const errorRef = ref<string>();
  const groupsRef = ref<unknown[]>([]);
  const processingRequiredRef = ref<boolean>(false);
  const runningRef = ref<boolean>(false);
  const syncingRef = ref<boolean>(false);
  const needsProcessingRef = computed<boolean>(() =>
    unwrap(processingRequiredRef) || unwrap(syncingRef) || unwrap(runningRef),
  );
  return {
    blockedReason: ref<string>(),
    empty: ref<boolean>(false),
    error: errorRef,
    exportBusy,
    exportCsv: vi.fn<() => void>(),
    exportProcessingRequired,
    filtered: ref<boolean>(false),
    groups: groupsRef,
    loadedAt: ref<number>(),
    loading: ref<boolean>(false),
    needsProcessing: needsProcessingRef,
    processingRequired: processingRequiredRef,
    provisional: computed<boolean>(() => !unwrap(errorRef) && unwrap(needsProcessingRef) && unwrap(groupsRef).length > 0),
    refresh: vi.fn<() => Promise<void>>(),
    restamp: vi.fn<() => boolean>(),
    rows: ref<unknown[]>([]),
    running: runningRef,
    syncing: syncingRef,
    timestamp: ref<number>(1735689599),
    triggerProcessing: vi.fn<() => Promise<boolean>>(),
    valuedAt,
    valuedIsToday,
    waitingForProcessing: computed<boolean>(() => !unwrap(errorRef) && unwrap(needsProcessingRef) && unwrap(groupsRef).length === 0),
  };
});

vi.mock('@/modules/statistics/historical-balances/use-as-of-date', async () => {
  const { ref } = await import('vue');
  return { useAsOfDate: (): Record<string, unknown> => ({ modelDay: ref('2024-12-31'), restamp, timestamp }) };
});
vi.mock('@/modules/statistics/historical-balances/use-historical-balances-at', () => ({
  useHistoricalBalancesAt: (): Record<string, unknown> => ({
    empty,
    error,
    groups,
    loadedAt,
    loading,
    needsProcessing,
    processingRequired,
    provisional,
    refresh,
    running,
    syncing,
    waitingForProcessing,
  }),
}));
vi.mock('@/modules/statistics/historical-balances/use-historical-balance-values', async (importOriginal) => {
  const { ref } = await import('vue');
  return {
    ...await importOriginal<typeof import('@/modules/statistics/historical-balances/use-historical-balance-values')>(),
    useHistoricalBalanceValues: (
      _groups: unknown,
      at: MaybeRefOrGetter<number>,
      isToday?: MaybeRefOrGetter<boolean>,
    ): Record<string, unknown> => {
      valuedAt.current = at;
      valuedIsToday.current = isToday;
      return { rows: ref([]) };
    },
  };
});
vi.mock('@/modules/statistics/historical-balances/use-historical-balances-view', async () => {
  const { computed, ref } = await import('vue');
  const { bigNumberify: toBigNumber } = await import('@rotki/common');
  return {
    useHistoricalBalancesView: (): Record<string, unknown> => ({
      accounts: ref([]),
      filtered,
      locations: ref([]),
      modelAccounts: ref([]),
      modelLocations: ref([]),
      modelMode: ref('collection'),
      modelSearch: ref(''),
      rows,
      summary: computed(() => ({ missingCount: 0, pendingCount: 0, spamCount: 0, total: toBigNumber('100') })),
    }),
  };
});
vi.mock('@/modules/statistics/historical-balances/use-historical-balances-export', () => ({
  useHistoricalBalancesExport: (source: { busy: MaybeRefOrGetter<boolean>; processingRequired: MaybeRefOrGetter<boolean> }): Record<string, unknown> => {
    exportBusy.current = source.busy;
    exportProcessingRequired.current = source.processingRequired;
    return { blockedReason, exportCsv };
  },
}));
vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: (): { triggerHistoricalBalancesProcessing: typeof triggerProcessing } => ({
    triggerHistoricalBalancesProcessing: triggerProcessing,
  }),
}));

function createWrapper({ showPresets = false }: { showPresets?: boolean } = {}): VueWrapper<InstanceType<typeof HistoricalBalancesView>> {
  return mount(HistoricalBalancesView, {
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        DateDisplay: true,
        FiatDisplay: true,
        HistoricalBalancesAsOf: !showPresets,
        RuiDateTimePicker: true,
        HistoricalBalancesFilters: true,
        HistoricalBalancesTable: true,
        NoDataScreen: {
          template: '<div><slot name="title" /><slot /></div>',
        },
      },
    },
  });
}

describe('historical balances view', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(blockedReason, undefined);
    set(empty, false);
    set(error, undefined);
    set(filtered, false);
    exportCsv.mockReset();
    set(groups, [{ asset: 'ETH' }]);
    set(loadedAt, undefined);
    set(loading, false);
    set(processingRequired, false);
    set(rows, [{ amount: bigNumberify('1'), asset: 'ETH' }]);
    set(running, false);
    set(syncing, false);
    set(timestamp, 1735689599);
    refresh.mockReset().mockResolvedValue();
    restamp.mockReset().mockReturnValue(false);
    triggerProcessing.mockReset().mockResolvedValue(true);
  });

  it('should offer to process events only while some are unprocessed', async () => {
    const wrapper = createWrapper();
    expect(wrapper.find('[data-testid=historical-balances-processing]').exists()).toBe(false);

    set(processingRequired, true);
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-processing]').exists()).toBe(true);
  });

  it('should stay busy after starting processing until the backend reports it finished', async () => {
    set(processingRequired, true);
    const wrapper = createWrapper();
    const processButton = (): DOMWrapper<Element> => wrapper.find('[data-testid=historical-balances-processing] button');

    await processButton().trigger('click');
    await flushPromises();

    expect(triggerProcessing).toHaveBeenCalledOnce();
    expect(refresh).not.toHaveBeenCalled();
    expect(processButton().attributes('disabled')).toBeDefined();

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();

    expect(processButton().attributes('disabled')).toBeUndefined();
  });

  it('should offer processing when a day comes back empty, since it may never have run', async () => {
    set(empty, true);
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-processing]').text()).toContain('historical_balances.processing.empty_message');
  });

  it('should stop offering processing once a run finished and the day is still empty', async () => {
    set(empty, true);
    const wrapper = createWrapper();

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-processing]').text()).toContain('historical_balances.processing.done_empty');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(false);
  });

  it('should still offer processing after a run when events are unprocessed again', async () => {
    const wrapper = createWrapper();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();

    set(processingRequired, true);
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should say so when the backend could not start processing', async () => {
    set(empty, true);
    triggerProcessing.mockResolvedValue(false);
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-process-not-started]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=historical-balances-process]').attributes('disabled')).toBeUndefined();
  });

  it('should show why starting processing failed', async () => {
    set(empty, true);
    triggerProcessing.mockRejectedValue(new Error('backend down'));
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.failed');
  });

  it('should price the shown balances at the day they were loaded for, not the one being loaded', () => {
    set(loadedAt, 1704067199);
    createWrapper();

    expect(toValue(valuedAt.current)).toBe(1704067199);
  });

  it('should match isToday to loadedAt rather than the requested timestamp while a date change is in flight', () => {
    const todayTs = Math.floor(Date.now() / 1000);
    const pastTs = 1704067199;

    set(loadedAt, pastTs);
    set(timestamp, todayTs);
    createWrapper();
    expect(toValue(valuedIsToday.current)).toBe(false);

    set(loadedAt, todayTs);
    set(timestamp, pastTs);
    expect(toValue(valuedIsToday.current)).toBe(true);
  });

  it('should stop using live prices at local midnight without moving the snapshot', async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date(2026, 6, 1, 23, 59, 58));
      const snapshot = Math.floor(Date.now() / 1000);
      set(loadedAt, snapshot);
      createWrapper();
      expect(toValue(valuedIsToday.current)).toBe(true);

      await vi.advanceTimersByTimeAsync(2000);

      expect(toValue(valuedIsToday.current)).toBe(false);
      expect(toValue(valuedAt.current)).toBe(snapshot);
      expect(refresh).not.toHaveBeenCalled();
    }
    finally {
      vi.useRealTimers();
    }
  });

  it('should advance Today and the year shortcuts at midnight even when viewing a past date', async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date(2026, 11, 31, 23, 59, 59));
      const wrapper = createWrapper({ showPresets: true });
      const presets = wrapper.getComponent(HistoricalBalancesAsOf);

      await vi.advanceTimersByTimeAsync(1000);
      await wrapper.get('[data-testid=historical-balances-preset-end-of-last-year]').trigger('click');
      await wrapper.get('[data-testid=historical-balances-preset-today]').trigger('click');
      expect(presets.emitted('update:modelValue')).toEqual([['2026-12-31'], ['2027-01-01']]);

      await vi.advanceTimersByTimeAsync(24 * 60 * 60 * 1000);
      await wrapper.get('[data-testid=historical-balances-preset-today]').trigger('click');
      expect(presets.emitted('update:modelValue')?.at(-1)).toEqual(['2027-01-02']);
    }
    finally {
      vi.useRealTimers();
    }
  });

  it('should price at the requested day before any balances have loaded', () => {
    createWrapper();

    expect(toValue(valuedAt.current)).toBe(1735689599);
  });

  it('should leave the reload to the timestamp when refresh moves today\'s as-of time', async () => {
    restamp.mockReturnValue(true);
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=historical-balances-refresh]').trigger('click');
    await flushPromises();

    expect(restamp).toHaveBeenCalledOnce();
    expect(refresh).not.toHaveBeenCalled();
  });

  it('should reload directly when refresh leaves a past day\'s as-of time alone', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=historical-balances-refresh]').trigger('click');
    await flushPromises();

    expect(refresh).toHaveBeenCalledOnce();
  });

  it('should export the shown balances when nothing blocks it', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=historical-balances-export]').trigger('click');

    expect(exportCsv).toHaveBeenCalledOnce();
  });

  it('should hold the export back while something blocks it', () => {
    set(blockedReason, 'prices loading');
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=historical-balances-export]').attributes('disabled')).toBeDefined();
  });

  it('should say under the total what the balances leave out', () => {
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=historical-balances-coverage]').text()).toBe('historical_balances.total.coverage');
  });

  it('should mark the total as filtered only while a filter narrows it', async () => {
    const wrapper = createWrapper();
    expect(wrapper.find('[data-testid=historical-balances-total-filtered]').exists()).toBe(false);

    set(filtered, true);
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-total-filtered]').exists()).toBe(true);
  });

  it('should show a single waiting state without the table or warning banner on an unprocessed day with no rows', async () => {
    set(groups, []);
    set(rows, []);
    set(processingRequired, true);
    set(blockedReason, 'historical_balances.export.blocked.processing');
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(true);
    expect(wrapper.get('[data-testid=historical-balances-waiting]').text()).toContain('historical_balances.processing.waiting_title');
    expect(wrapper.find('[data-testid=historical-balances-processing]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-total]').exists()).toBe(false);
    expect(wrapper.findComponent(HistoricalBalancesTable).exists()).toBe(false);
    expect(wrapper.text()).not.toContain('historical_balances.empty');
    expect(wrapper.get('[data-testid=historical-balances-export]').attributes('disabled')).toBeDefined();

    await wrapper.get('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();

    expect(triggerProcessing).toHaveBeenCalledOnce();
    expect(wrapper.find('[data-testid=historical-balances-waiting-progress]').exists()).toBe(true);
  });

  it('should pass background processing progress and phase to the waiting state when processing is already running', async () => {
    set(groups, []);
    set(rows, []);
    set(processingRequired, true);
    const wrapper = createWrapper();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingProgressed(
      HistoricalBalanceProcessingPhase.BALANCES,
      { current: 40, total: 100 },
    );
    await flushPromises();

    const waiting = wrapper.getComponent(HistoricalBalancesWaitingState);
    expect(waiting.props('processing')).toBe(true);
    expect(waiting.props('phase')).toBe(HistoricalBalanceProcessingPhase.BALANCES);
    expect(waiting.props('progress')).toEqual({ current: 40, total: 100 });
    expect(wrapper.get('[data-testid=historical-balances-waiting]').text()).toContain('historical_balances.processing.phase_balances');
    expect(wrapper.get('[data-testid=historical-balances-waiting-progress]').text()).toContain('historical_balances.processing.progress');
  });

  it('should stay busy on the waiting state while reloading after processing completes', async () => {
    set(groups, []);
    set(rows, []);
    set(processingRequired, true);
    const wrapper = createWrapper();
    const store = useHistoricalBalanceProcessingStore();

    await wrapper.get('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();
    store.notifyHistoricalBalanceProcessingStarted();
    await flushPromises();

    set(loading, true);
    store.notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();

    const waiting = wrapper.getComponent(HistoricalBalancesWaitingState);
    expect(waiting.props('processing')).toBe(true);
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-waiting-progress]').exists()).toBe(true);

    set(loading, false);
    await flushPromises();

    expect(wrapper.getComponent(HistoricalBalancesWaitingState).props('processing')).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should report a failed background processing pass on the waiting screen', async () => {
    set(groups, []);
    set(rows, []);
    set(processingRequired, true);
    const wrapper = createWrapper();
    const store = useHistoricalBalanceProcessingStore();

    await wrapper.get('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();
    store.notifyHistoricalBalanceProcessingStarted();
    store.notifyHistoricalBalanceProcessingCompleted();
    store.notifyHistoricalBalanceProcessingFailed('database is locked');
    await flushPromises();

    expect(wrapper.getComponent(HistoricalBalancesWaitingState).props('processing')).toBe(false);
    expect(wrapper.get('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.run_failed');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should clear a stale not-started message when a background pass starts', async () => {
    set(groups, []);
    set(rows, []);
    set(processingRequired, true);
    triggerProcessing.mockResolvedValueOnce(false);
    const wrapper = createWrapper();

    await wrapper.get('[data-testid=historical-balances-process]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid=historical-balances-process-not-started]').exists()).toBe(true);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingStarted();
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-process-not-started]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-waiting-progress]').exists()).toBe(true);
  });

  it('should show a failed background pass in the provisional banner', async () => {
    set(processingRequired, true);
    const wrapper = createWrapper();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingFailed('database is locked');
    await flushPromises();

    expect(wrapper.get('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.run_failed');
  });

  it('should label existing rows and total as provisional while events are unprocessed', async () => {
    set(processingRequired, true);
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(false);
    expect(wrapper.get('[data-testid=historical-balances-processing]').text()).toContain('historical_balances.processing.message');
    expect(wrapper.get('[data-testid=historical-balances-provisional-badge]').text()).toBe('historical_balances.provisional.badge');
    const table = wrapper.getComponent(HistoricalBalancesTable);
    expect(table.props('rows')).toEqual(get(rows));
  });

  it('should keep the table and warning banner when a filter hides all provisional rows', async () => {
    set(rows, []);
    set(filtered, true);
    set(processingRequired, true);
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-processing]').exists()).toBe(true);
    const table = wrapper.getComponent(HistoricalBalancesTable);
    expect(table.props('filtered')).toBe(true);
  });

  it('should render the table as processed and empty on a date before the first event', async () => {
    set(groups, []);
    set(rows, []);
    set(empty, true);
    set(filtered, true);
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-provisional-badge]').exists()).toBe(false);
    const table = wrapper.getComponent(HistoricalBalancesTable);
    expect(table.props('filtered')).toBe(false);
    expect(table.props('rows')).toEqual([]);
  });

  it('should pass filtered state to the table when filters match no rows on a processed day', async () => {
    set(rows, []);
    set(filtered, true);
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-processing]').exists()).toBe(false);
    const table = wrapper.getComponent(HistoricalBalancesTable);
    expect(table.props('filtered')).toBe(true);
  });

  it('should show a failure in place of the total', async () => {
    set(error, 'backend down');
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-testid=historical-balances-error]').text()).toContain('backend down');
    expect(wrapper.find('[data-testid=historical-balances-total]').exists()).toBe(false);
    expect(wrapper.findComponent(HistoricalBalancesWaitingState).exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'HistoricalBalancesTable' }).exists()).toBe(false);
  });

  it('should show syncing waiting state and block export while history sync is active', async () => {
    set(groups, []);
    set(rows, []);
    set(syncing, true);
    const wrapper = createWrapper();
    await flushPromises();

    const waiting = wrapper.getComponent(HistoricalBalancesWaitingState);
    expect(waiting.props('syncing')).toBe(true);
    expect(waiting.props('processing')).toBe(false);
    expect(wrapper.get('[data-testid=historical-balances-waiting]').text()).toContain('historical_balances.processing.syncing');
    expect(wrapper.findComponent(HistoricalBalancesTable).exists()).toBe(false);
    expect(toValue(exportProcessingRequired.current)).toBe(true);
    expect(toValue(exportBusy.current)).toBe(true);

    set(syncing, false);
    expect(toValue(exportBusy.current)).toBe(false);
    set(running, true);
    expect(toValue(exportBusy.current)).toBe(true);
  });
});
