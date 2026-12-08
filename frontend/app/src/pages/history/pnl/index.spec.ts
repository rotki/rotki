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
    hasRealizedEvents: { default: true, type: Boolean },
    health: { default: undefined, type: Object },
    numUnpricedEvents: { default: 0, type: Number },
    toTimestamp: { default: undefined, type: Number },
    unruledEventsCount: { default: 0, type: Number },
  },
  template: '<button data-testid="pnl-health-stub" @click="$emit(\'process-now\')" />',
});

const PnlInsightsRowStub = defineComponent({
  emits: ['select-year'],
  inheritAttrs: false,
  name: 'PnlInsightsRow',
  props: {
    fromTimestamp: { default: undefined, type: Number },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<button data-testid="pnl-insights-stub" @click="$emit(\'select-year\', \'2024\')" />',
});

const PnlKpiCardsStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlKpiCards',
  props: {
    openDataIssuesTotal: { default: 0, type: Number },
  },
  template: '<div data-testid="pnl-kpi-stub" />',
});

const PnlRulesAndSettingsSectionStub = defineComponent({
  inheritAttrs: false,
  name: 'PnlRulesAndSettingsSection',
  props: {
    periodKey: { default: undefined, type: String },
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
          PnlInsightsRow: PnlInsightsRowStub,
          PnlKpiCards: PnlKpiCardsStub,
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

  it('should render all report sections, forward loadedFilter timestamps, attribution flag, health counts, period key, and processNow, handle year drill-down, and confirm before triggering recalculate', async () => {
    const summary = makePnlSummary({
      health: { openDataIssues: { byKind: { negative_balance: 2 }, total: 2 }, stale: false, unprocessedFromTs: null },
      rulesAttributionComplete: false,
      unruledEventsCount: 3,
    });
    set(summaryRef, summary);
    set(filterRef, { fromTimestamp: 1704067200, toTimestamp: 1735689599 });
    set(loadedFilterRef, { fromTimestamp: 1735689600, toTimestamp: 1767225599 });
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(true);
    expect(wrapper.getComponent(PnlKpiCardsStub).props('openDataIssuesTotal')).toBe(2);
    expect(wrapper.find('[data-testid="pnl-insights-stub"]').exists()).toBe(true);
    expect(wrapper.getComponent(PnlInsightsRowStub).props('fromTimestamp')).toBe(1735689600);
    expect(wrapper.getComponent(PnlInsightsRowStub).props('toTimestamp')).toBe(1767225599);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(true);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('totals')).toEqual(summary.totals);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('fromTimestamp')).toBe(1735689600);
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props('toTimestamp')).toBe(1767225599);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('fromTimestamp')).toBe(1735689600);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('toTimestamp')).toBe(1767225599);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('hasRealizedEvents')).toBe(true);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('unruledEventsCount')).toBe(3);
    expect(wrapper.get('[data-testid="pnl-rules-stub"]').attributes('data-attribution-complete')).toBe('false');
    expect(wrapper.getComponent(PnlRulesAndSettingsSectionStub).props('periodKey')).toBe('1735689600:1767225599');
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);

    set(modelQuarter, Quarter.Q2);
    await wrapper.get('[data-testid="pnl-insights-stub"]').trigger('click');
    expect(get(modelQuarter)).toBe(Quarter.ALL);
    expect(get(modelYear)).toBe('2024');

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

  it('should disable recalculate while keeping period bar enabled during cost basis processing', () => {
    set(processingStateRef, ProcessingState.RUNNING);
    const wrapper = mountPage();

    const recalculateBtn = wrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(recalculateBtn.attributes('disabled')).toBeDefined();
    expect(recalculateBtn.attributes('data-loading')).toBe('true');
    expect(wrapper.getComponent(PnlPeriodBarStub).props('disabled')).toBe(false);
  });

  it('should show empty state when realized events are zero unless staleness affects the period, and show stale empty state with settings when stale in period', () => {
    set(summaryRef, makePnlSummary({
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 3,
    }));
    const emptyWrapper = mountPage();

    expect(emptyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(emptyWrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(emptyWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(emptyWrapper.get('[data-testid="pnl-empty-unruled-note"]').text()).toContain('history.pnl.empty.unruled_note');
    expect(emptyWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);
    expect(emptyWrapper.getComponent(PnlHealthAlertsStub).props('hasRealizedEvents')).toBe(false);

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

    // Staleness strictly AFTER the selected period (2025) still shows empty state & settings
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: Date.UTC(2026, 0, 15, 10, 0, 0) },
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 2,
    }));
    const staleAfterEmptyWrapper = mountPage();
    expect(staleAfterEmptyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(staleAfterEmptyWrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(staleAfterEmptyWrapper.get('[data-testid="pnl-empty-unruled-note"]').text()).toContain('history.pnl.empty.unruled_note');
    expect(staleAfterEmptyWrapper.find('[data-testid="pnl-empty-inspect-events"]').exists()).toBe(true);
    expect(staleAfterEmptyWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);

    // Staleness affecting the selected period renders stale-empty explanation card while keeping rules/settings visible
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 2,
    }));
    const staleEmptyWrapper = mountPage();

    expect(staleEmptyWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(staleEmptyWrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    const staleCard = staleEmptyWrapper.get('[data-testid="pnl-stale-empty-state"]');
    expect(staleCard.text()).toContain('history.pnl.empty.stale_title');
    expect(staleCard.text()).toContain('history.pnl.empty.stale_description');
    expect(staleEmptyWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);
    expect(staleEmptyWrapper.getComponent(PnlHealthAlertsStub).props('hasRealizedEvents')).toBe(false);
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
