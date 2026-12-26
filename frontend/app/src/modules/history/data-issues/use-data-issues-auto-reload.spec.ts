import { mount } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, nextTick, ref } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';

const syncCompleted = ref<boolean>(false);

vi.mock('@/modules/shell/sync-progress/use-sync-completed', () => ({
  useSyncCompleted: (): Record<string, unknown> => ({ syncCompleted }),
}));

function mountView(reload: () => Promise<void>, refreshList?: () => Promise<void>): ReturnType<typeof mount> {
  return mount(defineComponent({
    setup() {
      useDataIssuesAutoReload(reload, refreshList);
      return (): unknown => h('div');
    },
  }));
}

describe('useDataIssuesAutoReload', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(syncCompleted, false);
  });

  it('should refresh only the list when balance checks save evidence', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const refreshList = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload, refreshList);
    const reloadReport = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reloadReport);

    useDataIssueRemediationStore().notifyInvestigationsCompleted();
    await nextTick();

    expect(refreshList).toHaveBeenCalledOnce();
    expect(reload).not.toHaveBeenCalled();
    expect(reloadReport).not.toHaveBeenCalled();
  });

  it('should reload when a sync completes', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    set(syncCompleted, true);
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should reload when historical balance processing completes', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should reload when historical balance processing fails', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingFailed('boom');
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should reload when current balance detection completes', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    useHistoricalBalanceProcessingStore().notifyCurrentBalanceDetectionCompleted();
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should reload when an auto-remediation run completes', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    useDataIssueRemediationStore().notifyRemediationCompleted();
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should reload when issues are invalidated externally', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    mountView(reload);

    useDataIssuesInboxStore().notifyIssuesChanged(['eip155:1/erc20:0x1111']);
    await nextTick();

    expect(reload).toHaveBeenCalledOnce();
  });

  it('should register as an active reload listener while mounted and unregister on unmount', () => {
    const store = useDataIssuesInboxStore();
    expect(get(store.hasActiveReloadListeners)).toBe(false);

    const wrapper = mountView(vi.fn<() => Promise<void>>().mockResolvedValue(undefined));
    expect(get(store.hasActiveReloadListeners)).toBe(true);

    wrapper.unmount();
    expect(get(store.hasActiveReloadListeners)).toBe(false);
  });
});
