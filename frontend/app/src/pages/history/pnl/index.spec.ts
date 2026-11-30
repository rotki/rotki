import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, type VNodeChild } from 'vue';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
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
  summaryRef,
  utcRangeLabelRef,
} = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  return {
    errorRef: vueRef<string | undefined>(),
    filterRef: vueRef<PnlSummaryFilter>({ fromTimestamp: 1735689600, toTimestamp: 1767225599 }),
    isInvalidCustomRangeRef: vueRef<boolean>(false),
    loadingRef: vueRef<boolean>(false),
    modelCustomEnd: vueRef<number | undefined>(),
    modelCustomStart: vueRef<number | undefined>(),
    modelQuarter: vueRef<string>('all'),
    modelYear: vueRef<string>('2025'),
    processingFailureRef: vueRef<string | undefined>(),
    processingStateRef: vueRef<string>('idle'),
    processNow: vi.fn<() => Promise<void>>(),
    summaryRef: vueRef<PnlReportSummary | undefined>(),
    utcRangeLabelRef: vueRef<string | null>('Jan 1, 2025 – Dec 31, 2025 · UTC'),
  };
});

vi.mock('@/modules/history/pnl/use-pnl-report', () => ({
  usePnlReport: (): Record<string, unknown> => ({
    error: errorRef,
    filter: filterRef,
    isInvalidCustomRange: isInvalidCustomRangeRef,
    loading: loadingRef,
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    periodSlug: computed(() => '2025'),
    processingFailure: processingFailureRef,
    processingState: processingStateRef,
    processNow,
    refresh: vi.fn(),
    summary: summaryRef,
    utcRangeLabel: utcRangeLabelRef,
  }),
}));

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiButton',
  props: {
    disabled: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :disabled="disabled"><slot /></button>',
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

const PnlExportDialogStub = defineComponent({
  name: 'PnlExportDialog',
  props: {
    modelValue: { required: true, type: Boolean },
  },
  template: '<div data-testid="pnl-export-dialog-stub" :data-open="String(modelValue)" />',
});

function makeSummary(overrides: Partial<PnlReportSummary> = {}): PnlReportSummary {
  return {
    appliedRules: [],
    breakdowns: { byAsset: [], byCategory: [], byLocation: [], byMonth: [] },
    exportCounts: {
      acquisitions_and_transfers: 2,
      lot_disposals: 2,
      pnl_events: 2,
      rules_and_settings: 10,
      summary: 5,
    },
    health: {
      openDataIssues: { byKind: {}, total: 0 },
      stale: false,
      unprocessedFromTs: null,
    },
    insights: { deductibleFees: Zero, largestLoss: null, topGainer: null },
    method: CostBasisMethod.FIFO,
    profitCurrency: 'USD',
    settings: {
      costBasisMethod: CostBasisMethod.FIFO,
      ethStakingTaxableAfterWithdrawalEnabled: false,
      includeCrypto2crypto: true,
      includeFeesInCostBasis: true,
      includeGasCosts: true,
      mainCurrency: 'USD',
      taxfreeAfterPeriod: null,
      treatEth2AsEth: false,
    },
    totals: {
      basisRemoved: BigNumber('100'),
      disposalsTaxablePnl: BigNumber('50'),
      feesTaxablePnl: Zero,
      incomeTaxablePnl: Zero,
      lotsConsumedCount: 1,
      numEvents: 2,
      numUnpricedEvents: 0,
      proceeds: BigNumber('150'),
      taxablePnl: BigNumber('50'),
      taxfreeLotsCount: 0,
      taxfreePnl: Zero,
      totalPnl: BigNumber('50'),
    },
    unruledEventsCount: 0,
    ...overrides,
  };
}

describe('history pnl report page', () => {
  beforeEach(() => {
    set(errorRef, undefined);
    set(isInvalidCustomRangeRef, false);
    set(loadingRef, false);
    set(modelYear, '2025');
    set(modelQuarter, Quarter.ALL);
    set(processingFailureRef, undefined);
    set(processingStateRef, ProcessingState.IDLE);
    set(summaryRef, makeSummary());
    processNow.mockReset().mockResolvedValue(undefined);
  });

  function mountPage(): VueWrapper {
    return mount(PnlReportPage, {
      global: {
        stubs: {
          PnlBreakdownSection: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-breakdown-stub" />' }),
          PnlExportDialog: PnlExportDialogStub,
          PnlHealthAlerts: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-health-stub" />' }),
          PnlInsightsRow: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-insights-stub" />' }),
          PnlKpiCards: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-kpi-stub" />' }),
          PnlPeriodBar: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-period-stub" />' }),
          PnlRulesAndSettingsSection: defineComponent({ inheritAttrs: false, template: '<div data-testid="pnl-rules-stub" />' }),
          RouterLink: RouterLinkStub,
          RuiAlert: RuiAlertStub,
          RuiButton: RuiButtonStub,
          RuiProgress: defineComponent({ inheritAttrs: false, template: '<div data-testid="rui-progress-stub" />' }),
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

  it('should render all report sections and open export dialog when healthy with realized events', async () => {
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-insights-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-breakdown-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-rules-stub"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(false);

    const settingsLink = wrapper.getComponent(RouterLinkStub);
    expect(settingsLink.props('to')).toEqual({ name: '/settings/accounting/' });

    const exportBtn = wrapper.get('[data-testid="pnl-export-csv-button"]');
    expect(exportBtn.attributes('disabled')).toBeUndefined();
    expect(wrapper.get('[data-testid="pnl-export-dialog-stub"]').attributes('data-open')).toBe('false');

    await exportBtn.trigger('click');
    expect(wrapper.get('[data-testid="pnl-export-dialog-stub"]').attributes('data-open')).toBe('true');
  });

  it('should disable export CSV when cost basis is stale or processing', () => {
    set(summaryRef, makeSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
    }));
    const staleWrapper = mountPage();
    expect(staleWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();

    set(summaryRef, makeSummary());
    set(processingStateRef, ProcessingState.RUNNING);
    const processingWrapper = mountPage();
    expect(processingWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
  });

  it('should render empty state and disable export CSV when period has zero realized events and is not stale', () => {
    const base = makeSummary();
    set(summaryRef, makeSummary({
      totals: { ...base.totals, numEvents: 0 },
    }));
    const wrapper = mountPage();

    expect(wrapper.find('[data-testid="pnl-empty-state"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-stub"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
  });

  it('should disable export CSV when reloading, custom range is invalid, or reload fails while prior summary is mounted', () => {
    set(loadingRef, true);
    const reloadingWrapper = mountPage();
    expect(reloadingWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();

    set(loadingRef, false);
    set(isInvalidCustomRangeRef, true);
    const invalidRangeWrapper = mountPage();
    expect(invalidRangeWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();

    set(isInvalidCustomRangeRef, false);
    set(errorRef, 'Period query failed');
    const errorWithSummaryWrapper = mountPage();
    expect(errorWithSummaryWrapper.get('[data-testid="pnl-export-csv-button"]').attributes('disabled')).toBeDefined();
    expect(errorWithSummaryWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('Period query failed');
  });

  it('should show error alert with message content when summary fails to load and loading indicator before first summary arrives', () => {
    set(summaryRef, undefined);
    set(loadingRef, true);
    const loadingWrapper = mountPage();
    expect(loadingWrapper.find('[data-testid="pnl-report-loading"]').exists()).toBe(true);

    set(loadingRef, false);
    set(errorRef, 'Backend offline');
    const errorWrapper = mountPage();
    expect(errorWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('history.pnl.error');
    expect(errorWrapper.get('[data-testid="pnl-report-error"]').text()).toContain('Backend offline');
  });
});
