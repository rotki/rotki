import type { StatusCounts } from '@/modules/history/reconciliation/schemas';
import { flushPromises, mount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { type Ref, ref } from 'vue';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import DataIssuesTabs from '@/modules/history/data-issues/DataIssuesTabs.vue';
import { createRuiPlugin } from '@/plugins/rui';

const { currentRoute, refreshIssuesSummary, refreshReconciliationSummary } = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  return {
    currentRoute: vueRef({ params: { tab: 'reconciliation' } }),
    refreshIssuesSummary: vi.fn<() => Promise<void>>(async () => {}),
    refreshReconciliationSummary: vi.fn<() => Promise<void>>(async () => {}),
  };
});

vi.mock('vue-router', () => ({
  useRouter: (): { currentRoute: typeof currentRoute } => ({ currentRoute }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-auto-reload', () => ({
  useDataIssuesAutoReload: vi.fn(),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): { actionableCount: Ref<number>; refreshSummary: () => Promise<void> } => ({
    actionableCount: ref<number>(12),
    refreshSummary: refreshIssuesSummary,
  }),
}));

vi.mock('@/modules/history/reconciliation/use-bucket-reconciliation', () => ({
  useBucketReconciliation: (): {
    attention: Ref<number>;
    refreshSummary: () => Promise<void>;
    summaryFailed: Ref<boolean>;
    summaryUnavailable: Ref<boolean>;
    totals: Ref<StatusCounts>;
  } => ({
    attention: ref<number>(0),
    refreshSummary: refreshReconciliationSummary,
    summaryFailed: ref<boolean>(false),
    summaryUnavailable: ref<boolean>(false),
    totals: ref<StatusCounts>({ blocked: 0, mismatch: 0, notCompared: 0, pending: 0, reconciled: 0 }),
  }),
}));

describe('dataIssuesTabs', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    refreshIssuesSummary.mockClear();
    refreshReconciliationSummary.mockClear();
  });

  it('should refresh the issues tab badge count when cost basis processing reports progress', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);

    const wrapper = mount(DataIssuesTabs, {
      global: {
        plugins: [pinia, createRuiPlugin({})],
      },
    });
    await flushPromises();

    expect(wrapper.get('[data-testid="data-issues-tab-issues-count"]').text()).toBe('12');
    refreshIssuesSummary.mockClear();

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingProgressed(
      HistoricalBalanceProcessingPhase.COST_BASIS,
    );
    await flushPromises();

    expect(refreshIssuesSummary).toHaveBeenCalledTimes(1);
  });

  it('should suppress the profile-wide badge while reviewing issues in one report', async () => {
    const wrapper = mount(DataIssuesTabs, {
      global: { plugins: [createPinia(), createRuiPlugin({})] },
      props: { reportScoped: true },
    });

    expect(wrapper.find('[data-testid="data-issues-tab-issues-count"]').exists()).toBe(false);
    await wrapper.setProps({ reportScoped: false });
    expect(wrapper.get('[data-testid="data-issues-tab-issues-count"]').text()).toBe('12');
  });
});
