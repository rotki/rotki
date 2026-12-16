import { type ComponentMountingOptions, mount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, ref } from 'vue';
import { useStatisticsWatchers } from './use-statistics-watchers';
import '@test/i18n';

const mockFetchNetValue = vi.fn();
const mockPremium = ref<boolean>(false);
const mockLogged = ref<boolean>(true);
const mockLastBalanceSave = ref<number>(0);

vi.mock('@/modules/premium/use-premium', () => ({
  usePremium: vi.fn(() => mockPremium),
}));

vi.mock('@/modules/auth/use-session-auth-store', () => ({
  useSessionAuthStore: vi.fn(() => ({
    logged: mockLogged,
  })),
}));

vi.mock('@/modules/session/use-session-metadata-store', () => ({
  useSessionMetadataStore: vi.fn(() => ({
    lastBalanceSave: mockLastBalanceSave,
  })),
}));

vi.mock('@/modules/statistics/pricing/use-snapshot-rates', () => ({
  useSnapshotRates: vi.fn(),
}));

vi.mock('@/modules/statistics/use-statistics-data-fetching', () => ({
  useStatisticsDataFetching: vi.fn(() => ({
    fetchNetValue: mockFetchNetValue,
  })),
}));

function mountWithWatcher(options?: ComponentMountingOptions<object>): ReturnType<typeof mount> {
  return mount(defineComponent({
    setup() {
      useStatisticsWatchers();
      return {};
    },
    render: () => null,
  }), options);
}

describe('useStatisticsWatchers', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    mockFetchNetValue.mockResolvedValue(undefined);
    set(mockPremium, false);
    set(mockLogged, true);
    set(mockLastBalanceSave, 0);
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('should fetch net value when premium changes and user is logged in', async () => {
    const wrapper = mountWithWatcher();

    set(mockPremium, true);
    await flushPromises();

    expect(mockFetchNetValue).toHaveBeenCalledOnce();
    wrapper.unmount();
  });

  it('should not fetch net value when premium changes but user is not logged in', async () => {
    set(mockLogged, false);
    const wrapper = mountWithWatcher();

    set(mockPremium, true);
    await flushPromises();

    expect(mockFetchNetValue).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('should not fetch net value on initial setup (only on change)', async () => {
    const wrapper = mountWithWatcher();
    await flushPromises();

    expect(mockFetchNetValue).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('should fetch net value when lastBalanceSave advances after initial load', async () => {
    set(mockLastBalanceSave, 1_700_000_000);
    const wrapper = mountWithWatcher();

    set(mockLastBalanceSave, 1_700_003_600);
    await flushPromises();

    expect(mockFetchNetValue).toHaveBeenCalledOnce();
    wrapper.unmount();
  });

  it('should not fetch net value when lastBalanceSave is initialized from zero', async () => {
    const wrapper = mountWithWatcher();

    set(mockLastBalanceSave, 1_700_000_000);
    await flushPromises();

    expect(mockFetchNetValue).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('should not fetch net value when lastBalanceSave advances while logged out', async () => {
    set(mockLogged, false);
    set(mockLastBalanceSave, 1_700_000_000);
    const wrapper = mountWithWatcher();

    set(mockLastBalanceSave, 1_700_003_600);
    await flushPromises();

    expect(mockFetchNetValue).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});
