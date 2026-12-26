import { mount } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, KeepAlive, type Ref, ref, shallowRef } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { useDataIssuesPanelPolling } from '@/modules/history/data-issues/use-data-issues-panel-polling';

const syncCompleted = ref<boolean>(false);

vi.mock('@/modules/shell/sync-progress/use-sync-completed', () => ({
  useSyncCompleted: (): Record<string, unknown> => ({ syncCompleted }),
}));

const POLL_INTERVAL = 10_000;

/**
 * Mounts the composable inside a `<KeepAlive>` so it is deactivated rather than
 * unmounted when hidden, which is how the panel actually behaves.
 */
function mountPanel(
  hasRemediatingRows: Ref<boolean>,
  reload: () => Promise<void>,
  refreshList: () => Promise<void> = reload,
): {
  show: (visible: boolean) => Promise<void>;
  unmount: () => void;
} {
  const Panel = defineComponent({
    name: 'Panel',
    setup() {
      useDataIssuesPanelPolling(hasRemediatingRows, reload, refreshList);
      return (): unknown => h('div');
    },
  });

  const visible = shallowRef<boolean>(true);
  const wrapper = mount(defineComponent({
    setup() {
      return (): unknown => h(KeepAlive, null, [visible.value ? h(Panel) : null]);
    },
  }));

  return {
    show: async (next: boolean): Promise<void> => {
      set(visible, next);
      await wrapper.vm.$nextTick();
    },
    unmount: (): void => {
      wrapper.unmount();
    },
  };
}

describe('useDataIssuesPanelPolling', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setActivePinia(createPinia());
    set(syncCompleted, false);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('should refresh only visible rows for new evidence and defer hidden panel updates', async () => {
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const refreshList = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const panel = mountPanel(ref<boolean>(false), reload, refreshList);
    const store = useDataIssueRemediationStore();

    store.notifyInvestigationsCompleted();
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshList).toHaveBeenCalledOnce();
    expect(reload).not.toHaveBeenCalled();

    await panel.show(false);
    store.notifyInvestigationsCompleted();
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshList).toHaveBeenCalledOnce();
    expect(reload).not.toHaveBeenCalled();

    await panel.show(true);
    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should not poll while nothing is auto-remediating', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL * 3);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should poll once a row starts auto-remediating', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const remediating = ref<boolean>(false);
    const panel = mountPanel(remediating, reload);

    set(remediating, true);
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL * 2);

    expect(reload).toHaveBeenCalledTimes(2);
    panel.unmount();
  });

  it('should stop polling when the last remediating row settles', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const remediating = ref<boolean>(true);
    const panel = mountPanel(remediating, reload);
    set(remediating, false);
    await vi.advanceTimersByTimeAsync(0);
    reload.mockClear();

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL * 3);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should stop polling while hidden, so a backgrounded panel makes no requests', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const remediating = ref<boolean>(true);
    const panel = mountPanel(remediating, reload);
    await vi.advanceTimersByTimeAsync(0);

    await panel.show(false);
    reload.mockClear();
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL * 3);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should not start polling for a row that begins remediating while hidden, since KeepAlive leaves the watcher live on a panel nobody is looking at', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const remediating = ref<boolean>(false);
    const panel = mountPanel(remediating, reload);
    await panel.show(false);

    set(remediating, true);
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL * 3);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should resume polling when shown again with rows still remediating', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const remediating = ref<boolean>(true);
    const panel = mountPanel(remediating, reload);
    await panel.show(false);
    reload.mockClear();

    await panel.show(true);
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL);

    expect(reload).toHaveBeenCalled();
    panel.unmount();
  });

  it('should reload when a sync completes while visible', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);

    set(syncCompleted, true);
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should reload when historical balance processing completes while visible', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should reload when current balance detection completes while visible', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);

    useHistoricalBalanceProcessingStore().notifyCurrentBalanceDetectionCompleted();
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should catch up a current balance detection that completes while hidden', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);
    await panel.show(false);
    useHistoricalBalanceProcessingStore().notifyCurrentBalanceDetectionCompleted();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).not.toHaveBeenCalled();

    await panel.show(true);
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should defer a sync that completes while hidden instead of dropping it', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);
    await panel.show(false);

    set(syncCompleted, true);
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should catch up a deferred sync refresh once shown again', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);
    await panel.show(false);
    set(syncCompleted, true);
    await vi.advanceTimersByTimeAsync(0);

    await panel.show(true);
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should catch up only once, not on every later activation', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);
    await panel.show(false);
    set(syncCompleted, true);
    await vi.advanceTimersByTimeAsync(0);
    await panel.show(true);
    await vi.advanceTimersByTimeAsync(0);
    reload.mockClear();

    await panel.show(false);
    await panel.show(true);
    await vi.advanceTimersByTimeAsync(0);

    expect(reload).not.toHaveBeenCalled();
    panel.unmount();
  });

  it('should reload when issues are invalidated while visible and catch up when hidden', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const panel = mountPanel(ref(false), reload);

    useDataIssuesInboxStore().notifyIssuesChanged(['eip155:1/erc20:0x1111']);
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledOnce();

    reload.mockClear();
    await panel.show(false);
    useDataIssuesInboxStore().notifyIssuesChanged(['eip155:1/erc20:0x2222']);
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).not.toHaveBeenCalled();

    await panel.show(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledOnce();
    panel.unmount();
  });

  it('should track active reload listeners across KeepAlive deactivation, reactivation, and unmount', async () => {
    const store = useDataIssuesInboxStore();
    expect(get(store.hasActiveReloadListeners)).toBe(false);

    const panel = mountPanel(ref(false), vi.fn().mockResolvedValue(undefined));
    expect(get(store.hasActiveReloadListeners)).toBe(true);

    await panel.show(false);
    expect(get(store.hasActiveReloadListeners)).toBe(false);

    await panel.show(true);
    expect(get(store.hasActiveReloadListeners)).toBe(true);

    panel.unmount();
    expect(get(store.hasActiveReloadListeners)).toBe(false);
  });
});
