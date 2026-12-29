import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import type { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { BigNumber } from '@rotki/common';
import { makePnlBreakdownRow, makePnlSummary, makePnlTotals, makePnlUnruledEvent, makePnlUnruledEventGroup } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, h, nextTick, readonly, type VNodeChild } from 'vue';
import AccountingAssistant from '@/modules/history/data-issues/components/AccountingAssistant.vue';
import { CustomRangeError } from '@/modules/history/pnl/pnl-period';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';
import PnlReportPage from '@/pages/history/pnl/index.vue';

const {
  customRangeErrorRef,
  errorRef,
  hasProcessedSinceLoadRef,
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
  selectYear,
  summaryRef,
  utcRangeLabelRef,
} = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  const { Quarter: QuarterEnum } = await import('@/modules/settings/types/frontend-settings');
  const { ProcessingState: ProcessingStateConst } = await import('@/modules/statistics/historical-balances/use-historical-balances-processing');
  return {
    customRangeErrorRef: vueRef<CustomRangeError | null>(null),
    errorRef: vueRef<string | undefined>(),
    hasProcessedSinceLoadRef: vueRef<boolean>(false),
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
    selectYear: vi.fn<(year: string) => void>(),
    summaryRef: vueRef<PnlReportSummary | undefined>(),
    utcRangeLabelRef: vueRef<string | null>('Jan 1, 2025 – Dec 31, 2025 · UTC'),
  };
});

vi.mock('@/modules/history/pnl/use-pnl-report', () => ({
  usePnlReport: (): ReturnType<typeof usePnlReport> => ({
    customRangeError: computed<CustomRangeError | null>(() => get(customRangeErrorRef)),
    error: readonly(errorRef),
    hasProcessedSinceLoad: computed<boolean>(() => get(hasProcessedSinceLoadRef)),
    isInvalidCustomRange: computed<boolean>(() => get(isInvalidCustomRangeRef)),
    isProcessing: computed<boolean>(() => get(processingStateRef) === ProcessingState.RUNNING),
    isSnapshotUpdating: computed<boolean>(() =>
      get(loadingRef) && Boolean(get(summaryRef)) && !get(errorRef) && !get(isInvalidCustomRangeRef)),
    loadedFilter: computed<PnlSummaryFilter | undefined>(() => get(loadedFilterRef)),
    loading: readonly(loadingRef),
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    processingFailure: readonly(processingFailureRef),
    processingProgress: computed(() => undefined),
    processingState: computed<ProcessingState>(() => get(processingStateRef)),
    processNow,
    refresh,
    reprocessCostBasis,
    selectYear,
    summary: computed<PnlReportSummary | undefined>(() => get(summaryRef)),
    utcRangeLabel: computed<string | null>(() => get(utcRangeLabelRef)),
  }),
}));

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  props: {
    disabled: { default: false, type: Boolean },
    loading: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :disabled="disabled" :data-loading="String(loading)"><slot /></button>',
});

const RouterLinkStub = defineComponent({
  inheritAttrs: false,
  props: {
    custom: { default: false, type: Boolean },
    to: { required: true, type: [String, Object] },
  },
  setup(props, { attrs, slots }): () => VNodeChild {
    return () => (props.custom
      ? slots.default?.({ navigate: vi.fn() })
      : h('a', attrs, slots.default?.()));
  },
});

const PnlPeriodBarStub = defineComponent({
  inheritAttrs: false,
  props: {
    customRangeError: { default: null, type: String },
    method: { default: undefined, type: String },
    profitCurrency: { default: undefined, type: String },
    year: { default: undefined, type: String },
  },
  template: '<div data-testid="pnl-period-stub" :data-year="year" />',
});

const PnlBreakdownSectionStub = defineComponent({
  inheritAttrs: false,
  props: {
    disabled: { default: false, type: Boolean },
    fromTimestamp: { default: undefined, type: Number },
    totals: { required: true, type: Object },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<div data-testid="pnl-breakdown-stub" />',
});

const PnlHealthAlertsStub = defineComponent({
  emits: ['process-now', 'review-issues', 'rule-saved'],
  inheritAttrs: false,
  props: {
    filter: { default: undefined, type: Object },
    summary: { default: undefined, type: Object },
    updating: { default: false, type: Boolean },
  },
  template: `
    <button data-testid="pnl-health-stub" @click="$emit('process-now')" />
    <button data-testid="pnl-price-stub" @click="$emit('review-issues')" />
    <button data-testid="pnl-rule-stub" @click="$emit('rule-saved')" />
  `,
});

const PnlInsightsRowStub = defineComponent({
  emits: ['select-year'],
  inheritAttrs: false,
  props: {
    fromTimestamp: { default: undefined, type: Number },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<button data-testid="pnl-insights-stub" @click="$emit(\'select-year\', \'2024\')" />',
});

const PnlKpiCardsStub = defineComponent({
  inheritAttrs: false,
  props: {
    openDataIssues: { default: undefined, type: Object },
    partial: { default: false, type: Boolean },
  },
  template: '<div data-testid="pnl-kpi-stub" />',
});

const PnlExportActionStub = defineComponent({
  inheritAttrs: false,
  props: {
    filter: { default: undefined, type: Object },
    processing: { default: false, type: Boolean },
    summary: { default: undefined, type: Object },
    updating: { default: false, type: Boolean },
  },
  template: '<div data-testid="pnl-export-stub" />',
});

const PnlRulesAndSettingsSectionStub = defineComponent({
  inheritAttrs: false,
  props: {
    canReviewUnruled: { default: false, type: Boolean },
    disabled: { default: false, type: Boolean },
    hasRealizedEvents: { default: true, type: Boolean },
    periodKey: { required: true, type: String },
    rulesAttributionComplete: { required: true, type: Boolean },
  },
  template: '<div data-testid="pnl-rules-stub" :data-attribution-complete="String(rulesAttributionComplete)" />',
});

const RuiMenuStub = defineComponent({
  emits: ['update:modelValue'],
  inheritAttrs: false,
  props: {
    modelValue: { default: false, type: Boolean },
  },
  setup(props, { emit, slots }): () => VNodeChild {
    return () => h('div', [
      slots.activator?.({
        attrs: {
          onClick: () => emit('update:modelValue', !props.modelValue),
        },
      }),
      props.modelValue ? h('div', { 'data-testid': 'pnl-recalculate-confirm-popover' }, slots.default?.()) : null,
    ]);
  },
});

const PAGE_STUBS = {
  FiatDisplay: FiatDisplayStub,
  PnlBreakdownSection: PnlBreakdownSectionStub,
  PnlCostBasisSection: true,
  PnlExportAction: PnlExportActionStub,
  PnlHealthAlerts: PnlHealthAlertsStub,
  PnlInsightsRow: PnlInsightsRowStub,
  PnlKpiCards: PnlKpiCardsStub,
  PnlPeriodBar: PnlPeriodBarStub,
  PnlRulesAndSettingsSection: PnlRulesAndSettingsSectionStub,
  RouterLink: RouterLinkStub,
  RuiAlert: RuiAlertStub,
  RuiButton: RuiButtonStub,
  RuiMenu: RuiMenuStub,
  RuiProgress: defineComponent({ inheritAttrs: false, template: '<div v-bind="$attrs" />' }),
  TablePageLayout: defineComponent({
    inheritAttrs: false,
    props: { title: { default: () => [], type: Array } },
    template: '<div><slot name="buttons" /><slot /></div>',
  }),
};

describe('history pnl report page', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(customRangeErrorRef, null);
    set(errorRef, undefined);
    set(hasProcessedSinceLoadRef, false);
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
    selectYear.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  function mountPage(): VueWrapper {
    return mount(PnlReportPage, { global: { stubs: PAGE_STUBS } });
  }

  it('should link to setup until this profile enables annual close', async () => {
    const page = mountPage();
    expect(page.get('[data-testid="pnl-annual-setup"]').text()).toBe('accounting_settings.annual_close.setup');
    expect(page.find('[data-testid="pnl-annual-close"]').exists()).toBe(false);
    expect(page.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toContainEqual({
      hash: '#setting-annual-close',
      name: '/settings/accounting/',
    });

    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, annualCloseEnabled: true });
    await nextTick();
    expect(page.find('[data-testid="pnl-annual-setup"]').exists()).toBe(false);
    expect(page.get('[data-testid="pnl-annual-close"]').text()).toBe('history.annual_close.title');
    expect(page.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toContainEqual({ name: '/history/pnl/annual' });
  });

  it('should pass the loaded report and period to the account breakdown and disable expansion while loading', async () => {
    const summary = makePnlSummary();
    summary.breakdowns.byAccount = [{ assets: [], ...makePnlBreakdownRow({ key: 'main' }), location: 'kraken', locationLabel: 'Main' }];
    set(summaryRef, summary);
    const wrapper = mountPage();
    const section = wrapper.getComponent({ name: 'PnlCostBasisSection' });
    expect(section.props()).toMatchObject({ disabled: false, filter: get(loadedFilterRef), summary });
    set(loadingRef, true);
    await nextTick();
    expect(section.props('disabled')).toBe(true);
  });

  it('should offer readiness help only for problems affecting the loaded period', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: Date.UTC(2026, 0, 15) },
    }));
    const wrapper = mountPage();
    expect(wrapper.text()).not.toContain('ai_assistant.pnl_readiness');
    expect(wrapper.text()).toContain('ai_assistant.pnl_drivers');
    set(loadedFilterRef, { toTimestamp: 1798761599 });
    await nextTick();
    expect(wrapper.text()).toContain('ai_assistant.pnl_readiness');
    set(summaryRef, makePnlSummary({ totals: makePnlTotals({ numEvents: 0 }) }));
    await nextTick();
    expect(wrapper.findComponent(AccountingAssistant).exists()).toBe(false);
  });

  it('should preserve expanded prompts but prevent interaction during processing and reloads', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 1 }, total: 1 }, stale: false, unprocessedFromTs: null },
    }));
    const wrapper = mountPage();
    const cards = wrapper.findAllComponents(AccountingAssistant);
    expect(cards).toHaveLength(2);
    for (const card of cards)
      await card.get('[data-testid=accounting-assistant-toggle]').trigger('click');

    set(processingStateRef, ProcessingState.RUNNING);
    await nextTick();
    for (const card of cards)
      expect(card.element.closest('[inert]')).not.toBeNull();

    set(processingStateRef, ProcessingState.DONE);
    set(hasProcessedSinceLoadRef, true);
    set(loadingRef, true);
    await nextTick();
    expect(wrapper.findAll('[data-testid=accounting-assistant-preview]')).toHaveLength(2);
    set(hasProcessedSinceLoadRef, false);
    await nextTick();
    for (const card of cards)
      expect(card.element.closest('[inert]')).not.toBeNull();

    set(loadingRef, false);
    await nextTick();
    expect(wrapper.findAll('[data-testid=accounting-assistant-preview]')).toHaveLength(2);
    for (const card of cards)
      expect(card.element.closest('[inert]')).toBeNull();
  });

  it('should render report sections, forward props and processNow, and handle year drill-down', async () => {
    const summary = makePnlSummary({
      health: { openDataIssues: { byKind: { negative_balance: 2 }, total: 2 }, stale: false, unprocessedFromTs: null },
      rulesAttributionComplete: false,
      unruledEventsCount: 3,
    });
    set(summaryRef, summary);
    const wrapper = mountPage();

    expect(wrapper.getComponent(PnlKpiCardsStub).props('openDataIssues')).toEqual({
      byKind: { negative_balance: 2 },
      total: 2,
    });
    expect(wrapper.getComponent(PnlInsightsRowStub).props()).toMatchObject({
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });
    expect(wrapper.getComponent(PnlBreakdownSectionStub).props()).toMatchObject({
      fromTimestamp: 1735689600,
      totals: summary.totals,
      toTimestamp: 1767225599,
    });
    expect(wrapper.getComponent(PnlHealthAlertsStub).props()).toMatchObject({
      filter: { fromTimestamp: 1735689600, toTimestamp: 1767225599 },
      summary,
    });
    expect(wrapper.get('[data-testid="pnl-rules-stub"]').attributes('data-attribution-complete')).toBe('false');
    expect(wrapper.getComponent(PnlRulesAndSettingsSectionStub).props()).toMatchObject({
      hasRealizedEvents: true,
      periodKey: '1735689600:1767225599',
    });
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(wrapper.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toContainEqual({ name: '/settings/accounting/' });

    await wrapper.get('[data-testid="pnl-insights-stub"]').trigger('click');
    expect(selectYear).toHaveBeenCalledExactlyOnceWith('2024');

    await wrapper.get('[data-testid="pnl-health-stub"]').trigger('click');
    expect(processNow).toHaveBeenCalledTimes(1);
  });

  it('should compare price issues and excluded events separately when returning to the same quarter', async () => {
    const filter = { fromTimestamp: 1640995200, toTimestamp: 1648771199 };
    set(loadedFilterRef, filter);
    set(modelYear, '2022');
    set(modelQuarter, Quarter.Q1);
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 14 }, total: 33 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numUnpricedEvents: 9 }),
    }));
    const wrapper = mountPage();
    await wrapper.get('[data-testid="pnl-price-stub"]').trigger('click');
    const review = usePnlReviewStore();
    expect(review.getReturnQuery(filter)).toEqual({ quarter: Quarter.Q1, year: '2022' });
    expect(review.getReturnQuery({})).toBeUndefined();
    wrapper.unmount();

    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 13 }, total: 32 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numUnpricedEvents: 7, totalPnl: BigNumber('51.25') }),
    }));
    const returned = mountPage();
    const changes = returned.get('[data-testid="pnl-review-changes"]');
    expect(changes.text()).toContain('history.pnl.review.open_issues::32, 33');
    expect(changes.text()).toContain('history.pnl.review.unpriced::7, 9');
    expect(changes.text()).toContain('history.pnl.review.issues_count::13, 14');
    expect(changes.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['50', '51.25']);

    set(loadedFilterRef, {});
    await nextTick();
    expect(returned.find('[data-testid="pnl-review-changes"]').exists()).toBe(false);
    set(loadedFilterRef, filter);
    set(summaryRef, makePnlSummary({ profitCurrency: 'EUR' }));
    await nextTick();
    expect(returned.text()).toContain('history.pnl.review.incompatible');
    expect(returned.find('[data-testid="fiat-display"]').exists()).toBe(false);
    await returned.get('[data-testid="pnl-review-dismiss"]').trigger('click');
    expect(returned.find('[data-testid="pnl-review-changes"]').exists()).toBe(false);
  });

  it('should explain why fixing a related price can leave the excluded count unchanged', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 13 }, total: 13 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numUnpricedEvents: 8 }),
    }));
    const wrapper = mountPage();
    await wrapper.get('[data-testid="pnl-price-stub"]').trigger('click');
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 12 }, total: 12 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numUnpricedEvents: 8, totalPnl: BigNumber('-1950') }),
    }));
    await nextTick();
    const changes = wrapper.get('[data-testid="pnl-review-changes"]');
    expect(changes.text()).toContain('history.pnl.review.related');
    expect(changes.text()).toContain('history.pnl.review.unpriced::8, 8');
    expect(changes.text()).toContain('history.pnl.review.issues_count::12, 13');
    expect(changes.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['50', '-1950']);
  });

  it('should label a partial baseline and show other report issues when there were no price issues', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_cost_basis: 3 }, total: 3 }, stale: true, unprocessedFromTs: 0 },
      rulesAttributionComplete: false,
    }));
    const wrapper = mountPage();
    await wrapper.get('[data-testid="pnl-price-stub"]').trigger('click');
    expect(wrapper.text()).toContain('history.pnl.review.pending');
    set(summaryRef, makePnlSummary());
    await nextTick();
    const changes = wrapper.get('[data-testid="pnl-review-changes"]');
    expect(changes.text()).toContain('history.pnl.review.open_issues::0, 3');
    expect(changes.text()).toContain('history.pnl.review.partial');
    expect(changes.text()).not.toContain('history.pnl.review.issues_count');
  });

  it('should fetch the updated stale marker after a failed processing start', async () => {
    processNow.mockImplementationOnce(async () => set(processingStateRef, ProcessingState.FAILED));
    const wrapper = mountPage();
    await wrapper.get('[data-testid="pnl-rule-stub"]').trigger('click');
    expect(refresh).toHaveBeenCalledOnce();
    expect(processNow).toHaveBeenCalledOnce();
  });

  it('should process a saved rule incrementally and wait for complete attribution before comparing', async () => {
    set(summaryRef, makePnlSummary({
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventGroups: [makePnlUnruledEventGroup({ events: [makePnlUnruledEvent({ eventIdentifier: 123 })] })],
      unruledEventsCount: 1,
    }));
    const wrapper = mountPage();
    expect(wrapper.find('[data-testid="pnl-empty-unruled-note"]').exists()).toBe(false);
    expect(wrapper.getComponent(PnlRulesAndSettingsSectionStub).props('canReviewUnruled')).toBe(true);
    set(hasProcessedSinceLoadRef, true);
    await nextTick();
    expect(wrapper.getComponent(PnlRulesAndSettingsSectionStub).props('canReviewUnruled')).toBe(false);
    set(hasProcessedSinceLoadRef, false);
    await nextTick();
    processNow.mockImplementationOnce(async () => set(processingStateRef, ProcessingState.RUNNING));
    await wrapper.get('[data-testid="pnl-rule-stub"]').trigger('click');
    expect(processNow).toHaveBeenCalledOnce();
    expect(reprocessCostBasis).not.toHaveBeenCalled();
    const changes = wrapper.get('[data-testid="pnl-review-changes"]');
    expect(changes.text()).toContain('history.pnl.review.rule_saved');
    expect(changes.text()).toContain('history.pnl.review.pending');
    set(processingStateRef, ProcessingState.DONE);
    set(summaryRef, makePnlSummary({ rulesAttributionComplete: false }));
    await nextTick();
    expect(changes.text()).toContain('history.pnl.review.pending');
    expect(changes.find('[data-testid="fiat-display"]').exists()).toBe(false);
    set(summaryRef, makePnlSummary());
    await nextTick();
    expect(changes.text()).toContain('history.pnl.review.unruled::0, 1');
  });

  it('should compare successive saves with the first report until dismissal or a save in a different period', async () => {
    function report(unruledEventsCount: number, total: string): PnlReportSummary {
      return makePnlSummary({ totals: makePnlTotals({ totalPnl: BigNumber(total) }), unruledEventsCount });
    }

    set(summaryRef, report(44, '5000'));
    const wrapper = mountPage();
    const save = wrapper.get('[data-testid="pnl-rule-stub"]');
    await save.trigger('click');
    set(summaryRef, report(38, '5550.75'));
    await nextTick();
    await save.trigger('click');
    set(summaryRef, report(37, '5630'));
    await nextTick();

    const changes = wrapper.get('[data-testid="pnl-review-changes"]');
    expect(changes.text()).toContain('history.pnl.review.unruled::37, 44');
    expect(changes.findAll('[data-testid="fiat-display"]').map(item => item.text())).toEqual(['5000', '5630']);
    expect(processNow).toHaveBeenCalledTimes(2);

    await wrapper.get('[data-testid="pnl-review-dismiss"]').trigger('click');
    await save.trigger('click');
    expect(wrapper.get('[data-testid="pnl-review-changes"]').text()).toContain('history.pnl.review.unruled::37, 37');

    set(modelYear, '2023');
    set(loadedFilterRef, { fromTimestamp: 1672531200, toTimestamp: 1704067199 });
    set(summaryRef, report(8, '730'));
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-review-changes"]').exists()).toBe(false);
    await save.trigger('click');
    expect(wrapper.get('[data-testid="pnl-review-changes"]').text()).toContain('history.pnl.review.unruled::8, 8');
  });

  it('should include earlier price fixes when saving a rule during the same review', async () => {
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: { missing_price: 1 }, total: 1 }, stale: false, unprocessedFromTs: null },
      unruledEventsCount: 2,
    }));
    const wrapper = mountPage();
    await wrapper.get('[data-testid="pnl-price-stub"]').trigger('click');
    set(summaryRef, makePnlSummary());
    await nextTick();
    const changes = wrapper.get('[data-testid="pnl-review-changes"]');
    expect(changes.get('h2').text()).toBe('history.pnl.review.issues');
    await wrapper.get('[data-testid="pnl-rule-stub"]').trigger('click');
    expect(changes.text()).toContain('history.pnl.review.rule_saved');
    expect(changes.text()).toContain('history.pnl.review.issues_count::0, 1');
    expect(changes.text()).toContain('history.pnl.review.related');
    expect(changes.text()).toContain('history.pnl.review.unruled::0, 2');
  });

  it.each([
    { processed: true, reason: 'the summary is refreshing' },
    { processed: false, reason: 'attribution is incomplete' },
  ])('should keep the review expanded for the same period when $reason', async ({ processed }) => {
    const group = makePnlUnruledEventGroup();
    const initial = makePnlSummary({ unruledEventGroups: [group], unruledEventsCount: 2 });
    set(summaryRef, initial);
    const wrapper = mount(PnlReportPage, {
      global: { stubs: { ...PAGE_STUBS, AccountingRuleFormDialog: true, PnlHealthAlerts: false, PnlUnruledGroup: true } },
    });
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    set(hasProcessedSinceLoadRef, processed);
    set(loadingRef, processed);
    set(summaryRef, processed ? initial : makePnlSummary({ rulesAttributionComplete: false }));
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-unruled-toggle"]').exists()).toBe(false);

    set(hasProcessedSinceLoadRef, false);
    set(loadingRef, false);
    set(summaryRef, makePnlSummary({ unruledEventGroups: [group], unruledEventsCount: 1 }));
    await nextTick();
    expect(wrapper.get('[data-testid="pnl-unruled-toggle"]').attributes('aria-expanded')).toBe('true');
    set(loadedFilterRef, { fromTimestamp: 1672531200, toTimestamp: 1704067199 });
    await nextTick();
    expect(wrapper.get('[data-testid="pnl-unruled-toggle"]').attributes('aria-expanded')).toBe('false');
  });

  it('should confirm in a popover before recalculating and disable recalculate while processing', async () => {
    const wrapper = mountPage();
    const recalculateBtn = wrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(recalculateBtn.attributes('disabled')).toBeUndefined();
    expect(recalculateBtn.attributes('data-loading')).toBe('false');
    expect(wrapper.find('[data-testid="inline-confirm"]').exists()).toBe(false);

    await recalculateBtn.trigger('click');
    expect(reprocessCostBasis).not.toHaveBeenCalled();
    const confirmPanel = wrapper.get('[data-testid="inline-confirm"]');
    expect(confirmPanel.text()).toContain('history.pnl.actions.recalculate_confirm_title');
    expect(confirmPanel.text()).toContain('history.pnl.actions.recalculate_confirm_message');

    await wrapper.get('[data-testid="inline-confirm-cancel"]').trigger('click');
    expect(reprocessCostBasis).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="inline-confirm"]').exists()).toBe(false);

    await recalculateBtn.trigger('click');
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    expect(reprocessCostBasis).toHaveBeenCalledTimes(1);
    expect(wrapper.find('[data-testid="inline-confirm"]').exists()).toBe(false);

    set(processingStateRef, ProcessingState.RUNNING);
    const runningWrapper = mountPage();
    const disabledBtn = runningWrapper.get('[data-testid="pnl-recalculate-button"]');
    expect(disabledBtn.attributes('disabled')).toBeDefined();
    expect(disabledBtn.attributes('data-loading')).toBe('true');
  });

  it('should handle empty, stale-after-period, and stale-in-period states while keeping rules visible', () => {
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
    expect(emptyWrapper.getComponent(PnlRulesAndSettingsSectionStub).props('hasRealizedEvents')).toBe(false);
    expect(emptyWrapper.getComponent(PnlHealthAlertsStub).props('summary')).toMatchObject({ totals: { numEvents: 0 } });

    const inspectLink = emptyWrapper.findAllComponents(RouterLinkStub)
      .find(link => link.attributes('data-testid') === 'pnl-empty-inspect-events');
    assert(inspectLink);
    expect(inspectLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    set(summaryRef, makePnlSummary({ totals: makePnlTotals({ numEvents: 0 }), unruledEventsCount: 0 }));
    expect(mountPage().find('[data-testid="pnl-empty-unruled-note"]').exists()).toBe(false);

    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: Date.UTC(2026, 0, 15, 10, 0, 0) },
      totals: makePnlTotals({ numEvents: 0 }),
      unruledEventsCount: 2,
    }));
    const staleAfterWrapper = mountPage();
    expect(staleAfterWrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(staleAfterWrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(staleAfterWrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);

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
    expect(staleEmptyWrapper.getComponent(PnlRulesAndSettingsSectionStub).props('hasRealizedEvents')).toBe(false);
    expect(staleEmptyWrapper.getComponent(PnlHealthAlertsStub).props('summary')).toMatchObject({ totals: { numEvents: 0 } });
  });

  it('should hide stale sections, health, and calculation badge on invalid custom range', () => {
    set(customRangeErrorRef, CustomRangeError.INVERTED);
    set(isInvalidCustomRangeRef, true);
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-invalid-range-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(false);
    expect(wrapper.getComponent(PnlHealthAlertsStub).props('summary')).toBeUndefined();
    expect(wrapper.getComponent(PnlPeriodBarStub).props()).toEqual({
      customRangeError: CustomRangeError.INVERTED,
      method: undefined,
      profitCurrency: undefined,
      year: '2025',
    });
  });

  it('should keep the spending panel visible and busy while refreshing the report', async () => {
    set(loadedFilterRef, { counterparties: ['gas'] });
    set(summaryRef, makePnlSummary({
      spending: {
        assets: [{ amount: new BigNumber('0.01'), asset: 'ETH' }],
        priced: 1,
        unpriced: 0,
        value: new BigNumber(29),
      },
    }));
    const wrapper = mount(PnlReportPage, {
      global: {
        stubs: { ...PAGE_STUBS, AssetAmountDisplay: true, AssetDetails: true, PnlFilters: true, PnlPeriodBar: false, RuiButtonGroup: true },
      },
    });
    const selector = '[data-testid="pnl-spending"]';
    const panel = wrapper.get(selector);
    expect(panel.get('[data-testid="fiat-display"]').text()).toBe('29');
    set(loadingRef, true);
    await nextTick();
    expect(wrapper.get(selector).element).toBe(panel.element);
    expect(panel.attributes('aria-busy')).toBe('true');
    expect(panel.attributes('inert')).toBeDefined();
    set(loadingRef, false);
    await nextTick();
    expect(panel.attributes('aria-busy')).toBe('false');
    expect(panel.attributes('inert')).toBeUndefined();
  });

  it('should handle initial loading, reloading aria-busy state, error masking, and retry', async () => {
    set(summaryRef, undefined);
    set(loadingRef, true);
    const initialLoading = mountPage();
    expect(initialLoading.find('[data-testid="pnl-report-loading"]').exists()).toBe(true);
    expect(initialLoading.find('[data-testid="pnl-report-reloading"]').exists()).toBe(false);
    expect(initialLoading.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);

    set(summaryRef, makePnlSummary());
    const reloading = mountPage();
    const reloadingBar = reloading.get('[data-testid="pnl-report-reloading"]');
    expect(reloadingBar.classes()).toContain('absolute');
    expect(reloadingBar.attributes('role')).toBe('status');
    expect(reloadingBar.attributes('aria-label')).toBe('history.pnl.updating');
    expect(reloading.find('[data-testid="pnl-report-loading"]').exists()).toBe(false);
    expect(reloading.getComponent(PnlHealthAlertsStub).props('updating')).toBe(true);
    expect(reloading.getComponent(PnlBreakdownSectionStub).props('disabled')).toBe(true);
    const reloadingContent = reloading.get('[data-testid="pnl-report-content"]');
    expect(reloadingContent.attributes('aria-busy')).toBe('true');
    expect(reloadingContent.attributes('inert')).toBeDefined();

    set(summaryRef, makePnlSummary({ totals: makePnlTotals({ numEvents: 0 }) }));
    const reloadingEmpty = mountPage();
    const disabledInspectLink = reloadingEmpty.get('[data-testid="pnl-empty-inspect-events"]');
    expect(disabledInspectLink.attributes('role')).toBe('link');
    expect(disabledInspectLink.attributes('aria-disabled')).toBe('true');
    expect(disabledInspectLink.attributes('href')).toBeUndefined();
    expect(disabledInspectLink.attributes('tabindex')).toBeUndefined();

    set(summaryRef, makePnlSummary());
    set(loadingRef, false);
    const idlePage = mountPage();
    expect(idlePage.get('[data-testid="pnl-report-content"]').attributes('aria-busy')).toBe('false');
    expect(idlePage.get('[data-testid="pnl-report-content"]').attributes('inert')).toBeUndefined();
    expect(idlePage.getComponent(PnlHealthAlertsStub).props('updating')).toBe(false);
    expect(idlePage.getComponent(PnlBreakdownSectionStub).props('disabled')).toBe(false);

    set(errorRef, 'Period query failed');
    const reloadError = mountPage();
    expect(reloadError.get('[data-testid="pnl-report-error"]').text()).toContain('history.pnl.error');
    expect(reloadError.get('[data-testid="pnl-report-error"]').text()).toContain('Period query failed');
    expect(reloadError.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(reloadError.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(false);
    expect(reloadError.getComponent(PnlPeriodBarStub).props('method')).toBeUndefined();
    expect(reloadError.getComponent(PnlPeriodBarStub).props('profitCurrency')).toBeUndefined();
    expect(reloadError.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);

    await reloadError.get('[data-testid="pnl-report-retry"]').trigger('click');
    expect(refresh).toHaveBeenCalledTimes(1);

    set(summaryRef, undefined);
    set(errorRef, 'Backend offline');
    const initialError = mountPage();
    expect(initialError.get('[data-testid="pnl-report-error"]').text()).toContain('Backend offline');
    expect(initialError.find('[data-testid="pnl-health-stub"]').exists()).toBe(true);
  });

  it('should offer an inline retry when an interrupted load leaves no report', async () => {
    set(summaryRef, undefined);
    const wrapper = mountPage();
    expect(wrapper.get('[data-testid="pnl-report-interrupted"]').text()).toContain('history.pnl.interrupted');
    await wrapper.get('[data-testid="pnl-report-retry"]').trigger('click');
    expect(refresh).toHaveBeenCalledTimes(1);

    set(loadingRef, true);
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-report-interrupted"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-report-loading"]').exists()).toBe(true);
  });

  it('should mark totals as partial only while a pass has not covered the period', async () => {
    const health = { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 0 };
    set(summaryRef, makePnlSummary({ health }));
    set(processingStateRef, ProcessingState.RUNNING);
    const wrapper = mountPage();
    expect(wrapper.getComponent(PnlKpiCardsStub).props('partial')).toBe(true);
    expect(wrapper.getComponent(PnlExportActionStub).props()).toMatchObject({
      filter: { fromTimestamp: 1735689600, toTimestamp: 1767225599 },
      processing: true,
      summary: get(summaryRef),
    });

    set(summaryRef, makePnlSummary({ health: { ...health, unprocessedFromTs: Date.UTC(2025, 11, 31, 23, 59, 59, 999) } }));
    await nextTick();
    expect(wrapper.getComponent(PnlKpiCardsStub).props('partial')).toBe(true);

    set(summaryRef, makePnlSummary({ health: { ...health, unprocessedFromTs: Date.UTC(2026, 0, 1) } }));
    await nextTick();
    expect(wrapper.getComponent(PnlKpiCardsStub).props('partial')).toBe(false);

    set(errorRef, 'boom');
    await nextTick();
    expect(wrapper.getComponent(PnlExportActionStub).props('summary')).toBeUndefined();
  });

  it('should show one progress state while running on a stale empty period and handle populated, genuinely empty, and failed outcomes', async () => {
    const staleEmpty2023 = makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: Date.UTC(2023, 0, 1) },
      totals: makePnlTotals({ numEvents: 0 }),
    });
    set(modelYear, '2023');
    set(loadedFilterRef, { fromTimestamp: 1672531200, toTimestamp: 1704067199 });
    set(summaryRef, staleEmpty2023);
    set(processingStateRef, ProcessingState.RUNNING);

    const wrapper = mount(PnlReportPage, { global: { stubs: { ...PAGE_STUBS, PnlHealthAlerts: false } } });
    expect(wrapper.get('[data-testid="pnl-period-stub"]').attributes('data-year')).toBe('2023');
    expect(wrapper.find('[data-testid="pnl-processing-empty-state"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-process-now"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-recalculate-button"]').attributes('disabled')).toBeDefined();

    set(processingStateRef, ProcessingState.DONE);
    set(hasProcessedSinceLoadRef, true);
    set(loadingRef, true);
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-report-reloading"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);

    set(loadingRef, false);
    set(hasProcessedSinceLoadRef, false);
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numEvents: 4 }),
    }));
    await nextTick();
    expect(wrapper.get('[data-testid="pnl-period-stub"]').attributes('data-year')).toBe('2023');
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(true);

    // running -> genuinely empty
    set(processingStateRef, ProcessingState.RUNNING);
    set(summaryRef, staleEmpty2023);
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);

    set(processingStateRef, ProcessingState.DONE);
    set(summaryRef, makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: false, unprocessedFromTs: null },
      totals: makePnlTotals({ numEvents: 0 }),
    }));
    await nextTick();
    expect(wrapper.get('[data-testid="pnl-period-stub"]').attributes('data-year')).toBe('2023');
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);

    // running -> failed (Process now becomes actionable again)
    set(processingStateRef, ProcessingState.RUNNING);
    set(summaryRef, staleEmpty2023);
    await nextTick();
    expect(wrapper.find('[data-testid="pnl-process-now"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(false);

    set(processingFailureRef, 'Database locked');
    set(processingStateRef, ProcessingState.FAILED);
    await nextTick();
    expect(wrapper.get('[data-testid="pnl-period-stub"]').attributes('data-year')).toBe('2023');
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-process-failed"]').text()).toContain('Database locked');
    expect(wrapper.find('[data-testid="pnl-stale-empty-state"]').exists()).toBe(true);
    const retryProcessButton = wrapper.get('[data-testid="pnl-process-now"]');
    expect(retryProcessButton.attributes('disabled')).toBeUndefined();
    await retryProcessButton.trigger('click');
    expect(processNow).toHaveBeenCalledTimes(1);
  });
});
