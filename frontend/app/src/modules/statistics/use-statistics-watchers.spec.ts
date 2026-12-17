import { One } from '@rotki/common';
import { type ComponentMountingOptions, mount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, ref } from 'vue';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';
import { useStatisticsWatchers } from './use-statistics-watchers';
import '@test/i18n';

const mockFetchNetValue = vi.fn();
const mockPremium = ref<boolean>(false);
const mockLogged = ref<boolean>(true);

vi.mock('@/modules/premium/use-premium', () => ({
  usePremium: vi.fn(() => mockPremium),
}));

vi.mock('@/modules/auth/use-session-auth-store', () => ({
  useSessionAuthStore: vi.fn(() => ({
    logged: mockLogged,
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

  describe('when a new balance snapshot is saved', () => {
    function setLastBalanceSave(timestamp: number): void {
      const { lastBalanceSave } = storeToRefs(useSessionMetadataStore());
      set(lastBalanceSave, timestamp);
    }

    function setSnapshots(times: number[]): void {
      const { netValue } = storeToRefs(useStatisticsStore());
      set(netValue, { data: times.map(() => One), times });
    }

    it('should fetch net value when the snapshot is missing from the loaded series', async () => {
      setSnapshots([100]);
      setLastBalanceSave(100);
      const wrapper = mountWithWatcher();

      setLastBalanceSave(200);
      await flushPromises();

      expect(mockFetchNetValue).toHaveBeenCalledOnce();
      wrapper.unmount();
    });

    it('should fetch net value for the first snapshot of the user', async () => {
      const wrapper = mountWithWatcher();

      setLastBalanceSave(100);
      await flushPromises();

      expect(mockFetchNetValue).toHaveBeenCalledOnce();
      wrapper.unmount();
    });

    it('should not fetch net value when the series already has the snapshot', async () => {
      setSnapshots([100, 200]);
      const wrapper = mountWithWatcher();

      setLastBalanceSave(200);
      await flushPromises();

      expect(mockFetchNetValue).not.toHaveBeenCalled();
      wrapper.unmount();
    });

    it('should not fetch net value when the snapshot time is cleared', async () => {
      setLastBalanceSave(100);
      const wrapper = mountWithWatcher();

      setLastBalanceSave(0);
      await flushPromises();

      expect(mockFetchNetValue).not.toHaveBeenCalled();
      wrapper.unmount();
    });

    it('should not fetch net value when the user is not logged in', async () => {
      set(mockLogged, false);
      const wrapper = mountWithWatcher();

      setLastBalanceSave(100);
      await flushPromises();

      expect(mockFetchNetValue).not.toHaveBeenCalled();
      wrapper.unmount();
    });
  });
});
