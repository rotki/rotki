import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import type { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { makePnlSummary, makePnlTotals } from '@test/fixtures/pnl-report';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, readonly, type VNodeChild } from 'vue';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';
import PnlReportPage from '@/pages/history/pnl/index.vue';

const {
  errorRef,
  filterRef,
  isInvalidCustomRangeRef,
  loadingRef,
  modelCustomEnd,
  modelCustomStart,
  modelQuarter,
  modelYear,
  processingFailureRef,
  processingStateRef,
  processNow,
  refresh,
  reprocessCostBasis,
  summaryRef,
  utcRangeLabelRef,
} = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  const { Quarter: QuarterEnum } = await import('@/modules/settings/types/frontend-settings');
  const { ProcessingState: ProcessingStateConst } = await import('@/modules/statistics/historical-balances/use-historical-balances-processing');
  return {
    errorRef: vueRef<string | undefined>(),
    filterRef: vueRef<PnlSummaryFilter>({ fromTimestamp: 1735689600, toTimestamp: 1767225599 }),
    isInvalidCustomRangeRef: vueRef<boolean>(false),
    loadingRef: vueRef<boolean>(false),
    modelCustomEnd: vueRef<number | undefined>(),
    modelCustomStart: vueRef<number | undefined>(),
    modelQuarter: vueRef<Quarter>(QuarterEnum.ALL),
    modelYear: vueRef<string>('2025'),
    processingFailureRef: vueRef<string | undefined>(),
    processingStateRef: vueRef<ProcessingState>(ProcessingStateConst.IDLE),
    processNow: vi.fn<() => Promise<void>>(),
    refresh: vi.fn<() => Promise<void>>(),
    reprocessCostBasis: vi.fn<() => Promise<void>>(),
    summaryRef: vueRef<PnlReportSummary | undefined>(),
    utcRangeLabelRef: vueRef<string | null>('Jan 1, 2025 – Dec 31, 2025 · UTC'),
  };
});

vi.mock('@/modules/history/pnl/use-pnl-report', () => ({
  usePnlReport: (): ReturnType<typeof usePnlReport> => ({
    error: readonly(errorRef),
    filter: computed<PnlSummaryFilter>(() => get(filterRef)),
    isInvalidCustomRange: computed<boolean>(() => get(isInvalidCustomRangeRef)),
    loading: readonly(loadingRef),
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    processingFailure: readonly(processingFailureRef),
    processingState: readonly(processingStateRef),
    processNow,
    refresh,
    reprocessCostBasis,
    summary: computed<PnlReportSummary | undefined>(() => get(summaryRef)),
    utcRangeLabel: computed<string | null>(() => get(utcRangeLabelRef)),
  }),
}));

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiButton',
  props: {
    disabled: { default: false, type: Boolean },
    loading: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :disabled="disabled" :data-loading="String(loading)"><slot /></button>',
});

const RouterLinkStub = defineComponent({
  inheritAttrs: false,
  name: 'RouterLink',
  props: {
    custom: { default: false, type: Boolean },
    to: { required: true, type: [String, Object] },
  },
  setup(_, { slots }): () => VNodeChild {
    const navigate = vi.fn();
    return () => slots.default?.({ navigate });
  },
});

const PnlBreakdownSectionStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlBreakdownSection',
  props: {
    totals: { required: true, type: Object },
  },
  template: '<div data-testid="pnl-breakdown-stub" />',
});

const PnlHealthAlertsStub = defineComponent({
  emits: ['process-now'],
  inheritAttrs: false,
  name: 'PnlHealthAlerts',
  template: '<button data-testid="pnl-health-stub" @click="$emit(\'process-now\')" />',
});

const PnlExportDialogStub = defineComponent({
  name: 'PnlExportDialog',
  props: {
    modelValue: { required: true, type: Boolean },
  },
  template: '<div data-testid="pnl-export-dialog-stub" :data-open="String(modelValue)" />',
});

describe('history pnl report page', () => {
  beforeEach(() => {
    set(errorRef, undefined);
    set(isInvalidCustomRangeRef, false);
    set(loadingRef, false);
    set(modelYear, '2025');
    set(modelQuarter, Quarter.ALL);
    set(processingFailureRef, undefined);
    set(processingStateRef, ProcessingState.IDLE);
    set(summaryRef, makePnlSummary());
    processNow.mockReset().mockResolvedValue(undefined);
    refresh.mockReset().mockResolvedValue(undefined);
    reprocessCostBasis.mockReset().mockResolvedValue(undefined);
  });

  function mountPage(): VueWrapper {
    return mount(PnlReportPage, {
      global: {
        stubs: {
          PnlBreakdownSection: PnlBreakdownSectionStub,
          PnlExportDialog: PnlExportDialogStub,
          PnlHealthAlerts: PnlHealthAlertsStub,
          PnlInsightsRow: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-insights-stub" />' }),
          PnlKpiCards: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-kpi-stub" />' }),
          PnlPeriodBar: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-period-stub" />' }),
          PnlRulesAndSettingsSection: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-rules-stub" />' }),
          RouterLink: RouterLinkStub,
          RuiAlert: RuiAlertStub,
          RuiButton: RuiButtonStub,
          RuiProgress: defineComponent({ inheritAttrs: false, template: '<div v-bind="$attrs" />' }),
          RuiTooltip: RuiTooltipStub,
          TablePageLayout: defineComponent({
            inheritAttrs: false,
            props: { title: { default: () => [], type: Array } },
            template: '<div><slot name="buttons" /><slot /></div>',
          }),
        },
      },
    });
  }

  async function exportTooltipText(wrapper: VueWrapper): Promise<string> {
    const tooltip = wrapper.get('[data-testid="pnl-export-csv-tooltip"]');
    await tooltip.trigger('mouseover');
    return tooltip.text();
  }

  it('should render all report sections, forward totals and processNow, and open export dialog when healthy', async () => {
    const summary = makePnlSummary();
    set(summaryRef, summary);
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-insights-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(true);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('totals')).toEqual(summary.totals);
    expect(wrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);

    const settingsLink = wrapper.getComponent(RouterLinkStub);
    expect(settingsLink.props('to')).toEqual({ name: '/settings/accounting/' });

    await wrapper.get('[data-testid="pnl-health-stub"]').trigger('click');
    expect(processNow).toHaveBeenCalledTimes(1);

    const recalculateBtn = wrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(recalculateBtn.attributes('disabled')).toBeUndefined();
    expect(recalculateBtn.attributes('data-loading')).toBe('false');
    await recalculateBtn.trigger('click');
    expect(reprocessCostBasis).toHaveBeenCalledTimes(1);

    const exportBtn = wrapper.get('[data-testid="pnl-export-csv-button"]');
    expect(exportBtn.attributes('disabled')).toBeUndefined();
    expect(wrapper.get('[data-testid="pnl-export-dialog-stub"]').attributes('data-open')).toBe('false');

    await exportBtn.trigger('click');
    expect(wrapper.get('[data-testid="pnl-export-dialog-stub"]').attributes('data-open')).toBe('true');
  });

  it('should disable export CSV with specific tooltip reasons when cost basis is stale or processing', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
    }));
    const staleWrapper = mountPage();
    expect(staleWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(staleWrapper)).toContain('history.pnl.actions.export_disabled_stale');

    set(summaryRef, makePnlSummary());
    set(processingStateRef, ProcessingState.RUNNING);
    const processingWrapper = mountPage();
    expect(processingWrapper.get('[data-testid="pnl-recalculate-button"]').attributes('disabled')).toBeDefined();
    expect(processingWrapper.get('[data-testid="pnl-recalculate-button"]').attributes('data-loading')).toBe('true');
    expect(processingWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(processingWrapper)).toContain('history.pnl.actions.export_disabled_processing');
  });

  it('should keep export CSV enabled when realized events are zero but acquisitions exist, and disable when both are zero', async () => {
    set(summaryRef, makePnlSummary({
      exportCounts: {
        acquisitions_and_transfers: 3,
        lot_disposals: 0,
        pnl_events: 0,
        rules_and_settings: 17,
        summary: 0,
      },
      totals: makePnlTotals({ numEvents: 0 }),
    }));
    const acquisitionsOnlyWrapper = mountPage();

    expect(acquisitionsOnlyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(acquisitionsOnlyWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(acquisitionsOnlyWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeUndefined();

    set(summaryRef, makePnlSummary({
      exportCounts: {
        acquisitions_and_transfers: 0,
        lot_disposals: 0,
        pnl_events: 0,
        rules_and_settings: 17,
        summary: 0,
      },
      totals: makePnlTotals({ numEvents: 0 }),
    }));
    const fullyEmptyWrapper = mountPage();

    expect(fullyEmptyWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(fullyEmptyWrapper)).toContain('history.pnl.actions.export_disabled_empty');
  });

  it('should show reloading indicator and disable export CSV when reloading, custom range is invalid, or reload fails', async () => {
    set(loadingRef, true);
    const reloadingWrapper = mountPage();
    expect(reloadingWrapper.find('[data-testid="pnl-report-reloading"]').exists()).toBe(true);
    expect(reloadingWrapper.find('[data-testid="pnl-report-loading"]').exists()).toBe(false);
    expect(reloadingWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(reloadingWrapper)).toContain('history.pnl.actions.export_disabled_loading');

    set(loadingRef, false);
    set(isInvalidCustomRangeRef, true);
    const invalidRangeWrapper = mountPage();
    expect(invalidRangeWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(invalidRangeWrapper)).toContain('history.pnl.actions.export_disabled_invalid_range');

    set(isInvalidCustomRangeRef, false);
    set(errorRef, 'Period query failed');
    const errorWithSummaryWrapper = mountPage();
    expect(errorWithSummaryWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(await exportTooltipText(errorWithSummaryWrapper)).toContain('history.pnl.actions.export_disabled_error');
    expect(errorWithSummaryWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('Period query failed');
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(false);
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);
  });

  it('should show error alert with message content when summary fails to load and loading indicator before first summary arrives', () => {
    set(summaryRef, undefined);
    set(loadingRef, true);
    const loadingWrapper = mountPage();
    expect(loadingWrapper.find('[data-testid="pnl-report-loading"]').exists()).toBe(true);
    expect(loadingWrapper.find('[data-testid="pnl-report-reloading"]').exists()).toBe(false);
    expect(loadingWrapper.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);

    set(loadingRef, false);
    set(errorRef, 'Backend offline');
    const errorWrapper = mountPage();
    expect(errorWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('history.pnl.error');
    expect(errorWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('Backend offline');
    expect(errorWrapper.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);
  });
});
