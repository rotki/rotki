import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import type { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { makePnlSummary, makePnlTotals } from '@test/fixtures/pnl-report';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, h, readonly, type VNodeChild } from 'vue';
import { CustomRangeError } from '@/modules/history/pnl/pnl-period';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';
import PnlReportPage from '@/pages/history/pnl/index.vue';

const {
  customRangeErrorRef,
  errorRef,
  filterRef,
  isInvalidCustomRangeRef,
  loadedFilterRef,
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
    customRangeErrorRef: vueRef<CustomRangeError | null>(null),
    errorRef: vueRef<string | undefined>(),
    filterRef: vueRef<PnlSummaryFilter>({ fromTimestamp: 1735689600, toTimestamp: 1767225599 }),
    isInvalidCustomRangeRef: vueRef<boolean>(false),
    loadedFilterRef: vueRef<PnlSummaryFilter | undefined>({ fromTimestamp: 1735689600, toTimestamp: 1767225599 }),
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
    customRangeError: computed<CustomRangeError | null>(() => get(customRangeErrorRef)),
    error: readonly(errorRef),
    filter: computed<PnlSummaryFilter>(() => get(filterRef)),
    isInvalidCustomRange: computed<boolean>(() => get(isInvalidCustomRangeRef)),
    loadedFilter: computed<PnlSummaryFilter | undefined>(() => get(loadedFilterRef)),
    loading: readonly(loadingRef),
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    processingFailure: readonly(processingFailureRef),
    processingState: computed<ProcessingState>(() => get(processingStateRef)),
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
  setup(props, { attrs, slots }): () => VNodeChild {
    const navigate = vi.fn();
    return () => (props.custom
      ? slots.default?.({ navigate })
      : h('a', attrs, slots.default?.()));
  },
});

const RuiDialogStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiDialog',
  props: {
    modelValue: { default: false, type: Boolean },
  },
  template: '<div v-if="modelValue" v-bind="$attrs"><slot /></div>',
});

const RuiCardStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiCard',
  template: '<div v-bind="$attrs"><slot name="header" /><slot /><slot name="footer" /></div>',
});

const PnlPeriodBarStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlPeriodBar',
  props: {
    customRangeError: { default: null, type: String },
    disabled: { default: false, type: Boolean },
    method: { default: undefined, type: String },
    profitCurrency: { default: undefined, type: String },
    utcRangeLabel: { default: null, type: String },
  },
  template: '<div data-testid="pnl-period-stub" />',
});

const PnlBreakdownSectionStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlBreakdownSection',
  props: {
    fromTimestamp: { default: undefined, type: Number },
    totals: { required: true, type: Object },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<div data-testid="pnl-breakdown-stub" />',
});

const PnlHealthAlertsStub = defineComponent({
  emits: ['process-now'],
  inheritAttrs: false,
  name: 'PnlHealthAlerts',
  props: {
    fromTimestamp: { default: undefined, type: Number },
    health: { default: undefined, type: Object },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<button data-testid="pnl-health-stub" @click="$emit(\'process-now\')" />',
});

const PnlRulesAndSettingsSectionStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlRulesAndSettingsSection',
  props: {
    rulesAttributionComplete: { required: true, type: Boolean },
  },
  template: '<div data-testid="pnl-rules-stub" :data-attribution-complete="String(rulesAttributionComplete)" />',
});

describe('history pnl report page', () => {
  beforeEach(() => {
    set(customRangeErrorRef, null);
    set(errorRef, undefined);
    set(filterRef, { fromTimestamp: 1735689600, toTimestamp: 1767225599 });
    set(isInvalidCustomRangeRef, false);
    set(loadedFilterRef, { fromTimestamp: 1735689600, toTimestamp: 1767225599 });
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
          PnlHealthAlerts: PnlHealthAlertsStub,
          PnlInsightsRow: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-insights-stub" />' }),
          PnlKpiCards: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-kpi-stub" />' }),
          PnlPeriodBar: PnlPeriodBarStub,
          PnlRulesAndSettingsSection: PnlRulesAndSettingsSectionStub,
          RouterLink: RouterLinkStub,
          RuiAlert: RuiAlertStub,
          RuiButton: RuiButtonStub,
          RuiCard: RuiCardStub,
          RuiDialog: RuiDialogStub,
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

  it('should render all report sections, forward loadedFilter timestamps, attribution flag, and processNow, and confirm before triggering recalculate', async () => {
    const summary = makePnlSummary({ rulesAttributionComplete: false });
    set(summaryRef, summary);
    set(filterRef, { fromTimestamp: 1704067200, toTimestamp: 1735689599 });
    set(loadedFilterRef, { fromTimestamp: 1735689600, toTimestamp: 1767225599 });
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-insights-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(true);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('totals')).toEqual(summary.totals);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('fromTimestamp')).toBe(1735689600);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('toTimestamp')).toBe(1767225599);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('fromTimestamp')).toBe(1735689600);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('toTimestamp')).toBe(1767225599);
    expect(wrapper.get('[data-testid="pnl-rules-stub"]').attributes('data-attribution-complete')).toBe('false');
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);

    const settingsLink = wrapper.getComponent(RouterLinkStub);
    expect(settingsLink.props('to')).toEqual({ name: '/settings/accounting/' });

    await wrapper.get('[data-testid="pnl-health-stub"]').trigger('click');
    expect(processNow).toHaveBeenCalledTimes(1);

    const recalculateBtn = wrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(recalculateBtn.attributes('disabled')).toBeUndefined();
    expect(recalculateBtn.attributes('data-loading')).toBe('false');
    expect(wrapper.find('[data-testid="pnl-recalculate-confirm-dialog"]').exists()).toBe(false);

    await recalculateBtn.trigger('click');
    expect(reprocessCostBasis).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="pnl-recalculate-confirm-dialog"]').exists()).toBe(true);

    await wrapper.get('[data-testid="button-cancel"]').trigger('click');
    expect(reprocessCostBasis).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="pnl-recalculate-confirm-dialog"]').exists()).toBe(false);

    await recalculateBtn.trigger('click');
    await wrapper.get('[data-testid="button-confirm"]').trigger('click');
    expect(reprocessCostBasis).toHaveBeenCalledTimes(1);
    expect(wrapper.find('[data-testid="pnl-recalculate-confirm-dialog"]').exists()).toBe(false);
  });

  it('should disable recalculate and period bar while cost basis processing is running', () => {
    set(processingStateRef, ProcessingState.RUNNING);
    const wrapper = mountPage();

    const recalculateBtn = wrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(recalculateBtn.attributes('disabled')).toBeDefined();
    expect(recalculateBtn.attributes('data-loading')).toBe('true');
    expect(wrapper.getComponent(PnlPeriodBarStub).props('disabled')).toBe(true);
  });

  it('should show empty state with inspect events link, unruled note, and rules section when realized events are zero and cost basis is not stale', () => {
    set(summaryRef, makePnlSummary({
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 3,
    }));
    const emptyWrapper = mountPage();

    expect(emptyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(emptyWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(emptyWrapper.get('[data-testid="pnl-empty-unruled-note"]').text()).toContain('history.pnl.empty.unruled_note');
    expect(emptyWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);

    const inspectLink = emptyWrapper.findAllComponents(RouterLinkStub)
      .find(link => link.attributes('data-testid') === 'pnl-empty-inspect-events');
    assert(inspectLink);
    expect(inspectLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    set(summaryRef, makePnlSummary({
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 0,
    }));
    const zeroUnruledWrapper = mountPage();
    expect(zeroUnruledWrapper.find('[data-testid="pnl-empty-unruled-note"]').exists()).toBe(false);
    expect(zeroUnruledWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);

    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 2,
    }));
    const staleEmptyWrapper = mountPage();

    expect(staleEmptyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(staleEmptyWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(staleEmptyWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(false);
  });

  it('should hide stale sections, health, and calculation badge on invalid custom range', () => {
    set(customRangeErrorRef, CustomRangeError.INVERTED);
    set(isInvalidCustomRangeRef, true);
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-invalid-range-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(false);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('health')).toBeUndefined();
    expect(wrapper.getComponent(PnlPeriodBarStub).props('method')).toBeUndefined();
    expect(wrapper.getComponent(PnlPeriodBarStub).props('profitCurrency')).toBeUndefined();
    expect(wrapper.getComponent(PnlPeriodBarStub).props('customRangeError')).toBe(CustomRangeError.INVERTED);
  });

  it('should show reloading indicator and dim report sections while refreshing, hide stale badge and sections on reload error, and support retry', async () => {
    set(loadingRef, true);
    const reloadingWrapper = mountPage();
    expect(reloadingWrapper.find('[data-testid="pnl-report-reloading"]').exists()).toBe(true);
    expect(reloadingWrapper.find('[data-testid="pnl-report-loading"]').exists()).toBe(false);
    const reportContent = reloadingWrapper.get('[data-testid="pnl-report-content"]');
    expect(reportContent.attributes('aria-busy')).toBe('true');
    expect(reportContent.classes()).toContain('opacity-60');
    expect(reportContent.classes()).toContain('pointer-events-none');
    expect(reportContent.classes()).toContain('transition-opacity');

    set(loadingRef, false);
    const idleWrapper = mountPage();
    const idleContent = idleWrapper.get('[data-testid="pnl-report-content"]');
    expect(idleContent.attributes('aria-busy')).toBe('false');
    expect(idleContent.classes()).not.toContain('opacity-60');
    expect(idleContent.classes()).not.toContain('pointer-events-none');

    set(errorRef, 'Period query failed');
    const errorWithSummaryWrapper = mountPage();
    expect(errorWithSummaryWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('Period query failed');
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(false);
    expect(errorWithSummaryWrapper.getComponent(PnlPeriodBarStub).props('method')).toBeUndefined();
    expect(errorWithSummaryWrapper.getComponent(PnlPeriodBarStub).props('profitCurrency')).toBeUndefined();
    expect(errorWithSummaryWrapper.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);

    await errorWithSummaryWrapper.get('[data-testid="pnl-report-retry"]').trigger('click');
    expect(refresh).toHaveBeenCalledTimes(1);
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
