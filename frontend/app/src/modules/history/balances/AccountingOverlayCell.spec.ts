import type { EventOverlayStatus, UseAccountingOverlayReturn } from '@/modules/history/balances/use-accounting-overlay';
import type { HistoryEventEntry } from '@/modules/history/events/schemas';
import { bigNumberify, HistoryEventEntryType } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef, defineComponent, h, ref, type VNode } from 'vue';
import AccountingOverlayCell from '@/modules/history/balances/AccountingOverlayCell.vue';
import { type AccountingOverlayContext, provideAccountingOverlay } from '@/modules/history/balances/use-accounting-overlay-context';

let mockDirectionArrow: 'in' | 'out' | 'neutral' = 'neutral';

interface EventTypeData { color: string; direction: string; icon: string }

vi.mock('@/modules/history/events/mapping/use-history-event-mappings', () => ({
  useHistoryEventMappings: (): { getEventTypeData: () => ComputedRef<EventTypeData> } => ({
    getEventTypeData: (): ComputedRef<EventTypeData> => computed(() => ({ color: 'success', direction: mockDirectionArrow, icon: 'lu-arrow-down' })),
  }),
}));

const stubs = {
  AccountingOverlayBlocked: { props: ['stop', 'asset', 'eventIdentifier'], template: '<div class="blocked" :data-event="stop.eventIdentifier" :data-asset="asset" :data-row="eventIdentifier" />' },
  AccountingOverlayBuckets: { props: ['eventLocation', 'eventProtocol'], template: '<div class="buckets" :data-location="eventLocation" :data-protocol="eventProtocol ?? \'\'" />' },
  AccountingOverlaySparkline: { template: '<div class="sparkline" />' },
  AssetAmountDisplay: { props: ['amount', 'asset'], template: '<span class="amount">{{ amount?.toString() }}</span>' },
  RuiButton: { template: '<button class="button"><slot /></button>' },
  RuiIcon: { template: '<i class="icon" />' },
  RuiMenu: {
    emits: ['update:modelValue'],
    template: '<div class="menu"><button data-testid="open-breakdown" @click="$emit(\'update:modelValue\', true)" /><slot name="activator" :attrs="{}" /><slot /></div>',
  },
  RuiSkeletonLoader: { template: '<div class="skeleton" />' },
  RuiTooltip: { template: '<div class="tooltip"><slot name="activator" /><slot /></div>' },
};

function event(locationLabel: string | null, counterparty?: string | null, location: string = 'ethereum'): HistoryEventEntry {
  return createMock<Extract<HistoryEventEntry, { entryType: typeof HistoryEventEntryType.EVM_EVENT }>>({
    amount: bigNumberify('2'),
    asset: 'ETH',
    counterparty,
    entryType: HistoryEventEntryType.EVM_EVENT,
    identifier: 123,
    location,
    locationLabel,
    timestamp: 150_000,
  });
}

function hyperCoreEvent(): HistoryEventEntry {
  return createMock<Extract<HistoryEventEntry, { entryType: typeof HistoryEventEntryType.HISTORY_EVENT }>>({
    amount: bigNumberify('2'),
    asset: 'HYPE',
    entryType: HistoryEventEntryType.HISTORY_EVENT,
    identifier: 123,
    location: 'hyperliquid',
    locationLabel: '0xA',
    timestamp: 150_000,
  });
}

function mountCell(opts: {
  enabled: boolean;
  status?: EventOverlayStatus;
  balance?: string;
  locationLabel?: string | null;
  counterparty?: string | null;
  direction?: 'in' | 'out' | 'neutral';
  event?: HistoryEventEntry;
  overlay?: Partial<UseAccountingOverlayReturn>;
}): VueWrapper {
  mockDirectionArrow = opts.direction ?? 'neutral';
  const overlay: UseAccountingOverlayReturn = {
    balanceAfter: () => opts.balance === undefined ? undefined : bigNumberify(opts.balance),
    bucketsAt: () => [],
    registerEvent: () => () => {},
    refresh: async () => {},
    statusFor: () => opts.status ?? 'ready',
    stopFor: () => undefined,
    ...opts.overlay,
  };
  const context: AccountingOverlayContext = {
    enabled: ref(opts.enabled),
    overlay,
    series: { reset: () => {}, seriesFor: async () => undefined },
  };

  const host = defineComponent({
    setup() {
      provideAccountingOverlay(context);
      return (): VNode => h(AccountingOverlayCell, { event: opts.event ?? event(opts.locationLabel === undefined ? '0xA' : opts.locationLabel, opts.counterparty) });
    },
  });

  return mount(host, { global: { stubs } });
}

describe('accountingOverlayCell.vue', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('should look up and register the event ID, release it on unmount and mount the chart only once opened', async () => {
    const cleanup = vi.fn<() => void>();
    const registerEvent = vi.fn<(id: number) => () => void>(() => cleanup);
    const balanceAfter = vi.fn<(id: number) => ReturnType<UseAccountingOverlayReturn['balanceAfter']>>(() => bigNumberify('5'));
    const wrapper = mountCell({ enabled: true, overlay: { balanceAfter, registerEvent } });
    expect(registerEvent).toHaveBeenCalledExactlyOnceWith(123);
    expect(balanceAfter).toHaveBeenCalledWith(123);
    expect(wrapper.find('.sparkline').exists()).toBe(false);
    await wrapper.get('[data-testid=open-breakdown]').trigger('click');
    expect(wrapper.find('.sparkline').exists()).toBe(true);
    wrapper.unmount();
    expect(cleanup).toHaveBeenCalledOnce();
  });
  it('should render nothing when the overlay is disabled', () => {
    const wrapper = mountCell({ enabled: false });
    expect(wrapper.find('[data-testid=accounting-overlay-cell]').exists()).toBe(false);
  });

  it('should render the balance amount when ready', () => {
    const wrapper = mountCell({ balance: '12.5', enabled: true, status: 'ready' });
    expect(wrapper.find('[data-testid=accounting-overlay-cell]').exists()).toBe(true);
    expect(wrapper.find('.amount').text()).toBe('12.5');
  });

  it('should show a delta line for non-neutral events', () => {
    const wrapper = mountCell({ balance: '5', direction: 'in', enabled: true, status: 'ready' });
    expect(wrapper.find('[data-testid=overlay-delta]').exists()).toBe(true);
  });

  it('should not show a delta line for neutral events', () => {
    const wrapper = mountCell({ balance: '5', direction: 'neutral', enabled: true, status: 'ready' });
    expect(wrapper.find('[data-testid=overlay-delta]').exists()).toBe(false);
  });

  it('should render a skeleton while loading', () => {
    const wrapper = mountCell({ enabled: true, status: 'loading' });
    expect(wrapper.find('.skeleton').exists()).toBe(true);
    expect(wrapper.find('.amount').exists()).toBe(false);
  });

  it('should replace the balance with the stop placeholder when the event is blocked', () => {
    const wrapper = mountCell({
      balance: '5',
      enabled: true,
      overlay: { stopFor: () => ({ eventIdentifier: 7, groupIdentifier: 'group', issueId: 3 }) },
      status: 'blocked',
    });
    const blocked = wrapper.find('.blocked');
    expect(blocked.attributes('data-event')).toBe('7');
    expect(blocked.attributes('data-asset')).toBe('ETH');
    expect(blocked.attributes('data-row')).toBe('123');
    expect(wrapper.find('.amount').exists()).toBe(false);
  });

  it('should render a placeholder when the event has no account', () => {
    const wrapper = mountCell({ enabled: true, locationLabel: null, status: 'ready' });
    expect(wrapper.find('[data-testid=accounting-overlay-cell]').exists()).toBe(true);
    expect(wrapper.find('.amount').exists()).toBe(false);
  });

  it('should pass an event counterparty as the bucket protocol to highlight', () => {
    const wrapper = mountCell({ balance: '5', counterparty: 'aave-v3', enabled: true, status: 'ready' });
    expect(wrapper.find('.buckets').attributes('data-protocol')).toBe('aave-v3');
  });

  it('should treat a gas counterparty as the wallet bucket', () => {
    const wrapper = mountCell({ balance: '5', counterparty: 'gas', enabled: true, status: 'ready' });
    expect(wrapper.find('.buckets').attributes('data-protocol')).toBe('');
  });

  it('should highlight the HyperCore bucket for exchange events and the wallet for HyperEVM ones', () => {
    const core = mountCell({ balance: '5', enabled: true, event: hyperCoreEvent() });
    expect(core.find('.buckets').attributes('data-protocol')).toBe('bucket_hypercore');

    const evm = mountCell({ balance: '5', enabled: true, event: event('0xA', undefined, 'hyperliquid') });
    expect(evm.find('.buckets').attributes('data-protocol')).toBe('');
  });
});
