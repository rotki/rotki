import { runSpecWith } from '@test/utils/mocks/native-task';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import BalanceDivergenceView from '@/modules/history/balances/BalanceDivergenceView.vue';
import { useHistoryStore } from '@/modules/history/use-history-store';

const mockFindDivergence = vi.fn();
const mockFetchLocationLabels = vi.fn();
const mockRequestNavigation = vi.fn();
const mockSetHighlightTarget = vi.fn();

const { archiveState } = vi.hoisted(() => ({ archiveState: { cooling: false, hasArchive: true } }));

vi.mock('@/modules/settings/api/use-evm-nodes-api', () => ({
  useEvmNodesApi: (): object => ({
    fetchEvmNodes: async (): Promise<{ active: boolean; weight: number; isArchive: boolean; runtimeStatus?: string }[]> => [{
      active: true,
      isArchive: archiveState.hasArchive,
      runtimeStatus: archiveState.cooling ? 'cooling_down' : 'ready',
      weight: 1,
    }],
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({
    getChainName: (chain: string): string => chain === 'eth' ? 'Ethereum' : chain,
    getEvmChainName: (chain: string): string | undefined => chain === 'eth' ? 'ethereum' : undefined,
    isEvm: (chain: string): boolean => chain === 'eth',
    matchChain: (location: string): string | undefined => ['eth', 'ethereum'].includes(location) ? 'eth' : undefined,
  }),
}));

vi.mock('@/modules/balances/api/use-historical-balances-api', () => ({
  useHistoricalBalancesApi: (): object => ({
    findHistoricalBalanceDivergence: mockFindDivergence,
  }),
}));

const { taskControl } = vi.hoisted<{ taskControl: { failure: Record<string, unknown> | null } }>(() => ({ taskControl: { failure: null } }));

const runTask = vi.fn();
runTask.mockImplementation(async (task: () => Promise<unknown>): Promise<unknown> => {
  await task();
  const failure = taskControl.failure;
  return failure ? err(TaskFailed({ message: String(failure.message) })) : ok(makeDivergenceResult().result);
});

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): object => ({
    statusOf: () => ({ active: false, everCompleted: false, pending: false, running: false }),
    submitTask: runSpecWith(runTask),
  }),
}));

vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: (): object => ({
    fetchLocationLabels: mockFetchLocationLabels,
  }),
}));

vi.mock('@/modules/history/events/use-history-event-navigation', () => ({
  HighlightTargetTypes: {
    ACCOUNTING_EVENT: 'accountingEvent',
  },
  useHistoryEventNavigation: (): object => ({
    requestNavigation: mockRequestNavigation,
    setHighlightTarget: mockSetHighlightTarget,
  }),
}));

const stubs = {
  AssetAmountDisplay: { props: ['amount', 'asset'], template: '<span class="amount">{{ amount?.toString() }}</span>' },
  AssetSelect: defineComponent({
    emits: ['update:modelValue'],
    props: {
      label: String,
      modelValue: String,
    },
    template: '<label><span>{{ label }}</span><input data-testid="asset-select-input" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" /></label>',
  }),
  ChainSelect: defineComponent({
    emits: ['update:modelValue'],
    props: {
      items: Array,
      label: String,
      modelValue: String,
    },
    template: '<label><span>{{ label }}</span><select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in items" :key="item" :value="item">{{ item }}</option></select></label>',
  }),
  DateTimeRangePicker: defineComponent({
    emits: ['update:start', 'update:end'],
    props: {
      end: Number,
      start: Number,
    },
    template: '<div><input data-testid="period-start-input" :value="start ?? \'\'" @input="$emit(\'update:start\', $event.target.value ? Number($event.target.value) : undefined)" /><input data-testid="period-end-input" :value="end ?? \'\'" @input="$emit(\'update:end\', $event.target.value ? Number($event.target.value) : undefined)" /></div>',
  }),
  LocationLabelSelector: defineComponent({
    emits: ['update:modelValue'],
    props: {
      label: String,
      modelValue: String,
      options: Array,
    },
    template: '<label><span>{{ label }}</span><select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in options" :key="item.locationLabel" :value="item.locationLabel">{{ item.locationLabel }}</option></select></label>',
  }),
  RuiButton: defineComponent({
    props: {
      disabled: Boolean,
      loading: Boolean,
    },
    template: '<button :disabled="disabled"><slot name="prepend" /><slot /></button>',
  }),
  RuiIcon: { template: '<i class="icon" />' },
  RuiTooltip: { template: '<div><slot name="activator" /><slot /></div>' },
  I18nT: { template: '<span><slot name="chain" /><slot name="link" /></span>' },
  InternalLink: { template: '<a><slot /></a>' },
  HashLink: { props: ['text'], template: '<span class="hash">{{ text }}</span>' },
  RuiAlert: { props: ['type', 'title', 'description'], template: '<div class="alert" :data-type="type">{{ title }}{{ description }}<slot /></div>' },
  HistoryEventNote: { props: ['notes'], template: '<div class="notes">{{ notes }}</div>' },
};

function makeDivergenceResult(): { result: Record<string, unknown>; success: boolean } {
  return {
    result: {
      address: '0xA',
      asset: 'ETH',
      firstDiverged: {
        blockNumber: 12,
        difference: '0.1',
        eventIdentifier: 102,
        groupIdentifier: `1${'b'.repeat(64)}`,
        onchainBalance: '4.9',
        timestamp: 200,
        trackedBalance: '5',
        txHash: `0x${'b'.repeat(64)}`,
      },
      lastMatching: {
        blockNumber: 11,
        difference: '0',
        eventIdentifier: 101,
        groupIdentifier: `1${'a'.repeat(64)}`,
        onchainBalance: '5',
        timestamp: 100,
        trackedBalance: '5',
        txHash: `0x${'a'.repeat(64)}`,
      },
      location: 'ethereum',
      probes: [],
      status: 'diverged',
      tolerance: '0',
      totalEvents: 2,
    },
    success: true,
  };
}

function mountView(): VueWrapper {
  const pinia = createPinia();
  setActivePinia(pinia);
  useHistoryStore().setLocationLabels([]);
  useBlockchainAccountsStore().updateAccounts('eth', [{
    address: '0xA',
    chain: 'eth',
    kind: 'address',
  }]);
  mockFindDivergence.mockResolvedValue({ taskId: 1 });

  return mount(BalanceDivergenceView, {
    global: {
      plugins: [pinia],
      stubs,
    },
  });
}

describe('balanceDivergenceView.vue', () => {
  beforeEach(() => {
    archiveState.cooling = false;
    archiveState.hasArchive = true;
    taskControl.failure = null;
    mockFetchLocationLabels.mockResolvedValue(undefined);
    mockFindDivergence.mockReset();
    mockRequestNavigation.mockReset();
    mockSetHighlightTarget.mockReset();
  });

  it('should find divergence for the selected scope and navigate to a boundary event', async () => {
    const wrapper = mountView();

    await nextTick();
    await flushPromises();
    await wrapper.find('[data-testid=asset-select-input]').setValue('ETH');
    await wrapper.find('[data-testid=find-divergence]').trigger('click');
    await flushPromises();

    expect(mockFindDivergence).toHaveBeenCalledWith({
      address: '0xA',
      asset: 'ETH',
      evmChain: 'ethereum',
    });
    expect(wrapper.find('[data-testid=divergence-boundary][data-key=last_matching]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=divergence-boundary][data-key=first_diverged]').exists()).toBe(true);
    expect(wrapper.get('[data-testid=divergence-footer]').text()).toContain('balance_divergence.checked');
    expect(wrapper.find('[data-testid=divergence-outcome]').exists()).toBe(false);

    await wrapper.find('[data-testid=view-divergence][data-key=last_matching]').trigger('click');

    expect(mockSetHighlightTarget).toHaveBeenCalledWith('accountingEvent', {
      groupIdentifier: `1${'a'.repeat(64)}`,
      identifier: 101,
    });
    expect(mockRequestNavigation).toHaveBeenCalledWith({
      assetFilter: 'ETH',
      highlightedAccountingEvent: 101,
      targetGroupIdentifier: `1${'a'.repeat(64)}`,
    });
  });

  it('should show a temporary warning during archive cooldown', async () => {
    archiveState.cooling = true;
    const wrapper = mountView();
    await flushPromises();

    expect(wrapper.find('[data-testid=balance-divergence-unavailable]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=balance-divergence-missing-archive]').exists()).toBe(false);
    expect(wrapper.get('[data-testid=find-divergence]').attributes('disabled')).toBeDefined();
  });

  it('should block the search and link to rpc settings when the selected chain has no archive node', async () => {
    archiveState.hasArchive = false;
    const wrapper = mountView();

    await nextTick();
    await flushPromises();

    expect(wrapper.find('[data-testid=balance-divergence-missing-archive]').exists()).toBe(true);
    expect(wrapper.get('[data-testid=balance-divergence-missing-archive]').text()).toContain('Ethereum');
    expect(wrapper.find('[data-testid=find-divergence]').attributes('disabled')).toBeDefined();
  });

  it('should render an actionable failure as an alert with the parsed message', async () => {
    taskControl.failure = {
      cancelled: false,
      message: 'No historical wallet balance data found for eip155:1/erc20:0xA at 0xA on ethereum',
      skipped: false,
      success: false,
    };
    const wrapper = mountView();

    await nextTick();
    await flushPromises();
    await wrapper.find('[data-testid=asset-select-input]').setValue('ETH');
    await wrapper.find('[data-testid=find-divergence]').trigger('click');
    await flushPromises();

    const alert = wrapper.find('[data-testid=divergence-error]');
    expect(wrapper.find('[data-testid=divergence-error]').exists()).toBe(true);
    expect(alert.text()).toContain('balance_divergence.search_failed');
    expect(wrapper.text()).not.toContain('No historical wallet balance data');
  });

  it('should pass the selected time period bounds and disable search when the range is inverted', async () => {
    const wrapper = mountView();

    await nextTick();
    await flushPromises();
    await wrapper.find('[data-testid=asset-select-input]').setValue('ETH');
    await wrapper.find('[data-testid=period-start-input]').setValue('2000');
    await wrapper.find('[data-testid=period-end-input]').setValue('1000');

    expect(wrapper.find('[data-testid=find-divergence]').attributes('disabled')).toBeDefined();

    await wrapper.find('[data-testid=period-start-input]').setValue('1000');
    await wrapper.find('[data-testid=period-end-input]').setValue('2000');
    expect(wrapper.find('[data-testid=find-divergence]').attributes('disabled')).toBeUndefined();

    await wrapper.find('[data-testid=find-divergence]').trigger('click');
    await flushPromises();

    expect(mockFindDivergence).toHaveBeenCalledWith({
      address: '0xA',
      asset: 'ETH',
      evmChain: 'ethereum',
      fromTimestamp: 1000,
      toTimestamp: 2000,
    });
  });

  it('should drop an in-flight result when the period or selection changes before it finishes', async () => {
    let finishTask = (): void => {};
    runTask.mockImplementationOnce(async (task: () => Promise<unknown>): Promise<unknown> => {
      await task();
      return new Promise((resolve) => {
        finishTask = (): void => resolve(ok(makeDivergenceResult().result));
      });
    });

    const wrapper = mountView();

    await nextTick();
    await flushPromises();
    await wrapper.find('[data-testid=asset-select-input]').setValue('ETH');
    await wrapper.find('[data-testid=period-start-input]').setValue('1000');
    await wrapper.find('[data-testid=find-divergence]').trigger('click');
    await flushPromises();

    await wrapper.find('[data-testid=period-start-input]').setValue('2000');
    await nextTick();

    finishTask();
    await flushPromises();

    expect(wrapper.find('[data-testid=divergence-comparison]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=divergence-outcome]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=divergence-error]').exists()).toBe(false);
  });
});
