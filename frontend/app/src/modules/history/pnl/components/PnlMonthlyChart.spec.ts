import type { Ref } from 'vue';
import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { mockTranslate } from '@test/i18n';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia } from 'pinia';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import PnlMonthlyChart from '@/modules/history/pnl/components/PnlMonthlyChart.vue';
import { formatUtcMonth } from '@/modules/history/pnl/pnl-period';

const { mockLocale } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { mockLocale: ref<string>('') };
});

vi.mock('vue-i18n', () => ({
  useI18n: (): { locale: Ref<string>; t: typeof mockTranslate } => ({
    locale: mockLocale,
    t: mockTranslate,
  }),
}));

function mountChart(props: Partial<InstanceType<typeof PnlMonthlyChart>['$props']> = {}): VueWrapper {
  return mount(PnlMonthlyChart, {
    global: {
      plugins: [createPinia()],
      stubs: {
        FiatDisplay: FiatDisplayStub,
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
        RuiTooltip: RuiTooltipStub,
      },
    },
    props: {
      byMonth: [],
      profitCurrency: 'USD',
      shouldShowAmount: true,
      ...props,
    },
  });
}

describe('pnlMonthlyChart', () => {
  afterEach(() => {
    set(mockLocale, '');
  });

  it('should render the empty state and use a text-base section heading when there are no monthly buckets', () => {
    const wrapper = mountChart({ byMonth: [] });

    expect(wrapper.find('[data-testid="pnl-chart-empty"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bars"]').exists()).toBe(false);
    expect(wrapper.get('h2').classes()).toContain('text-base');
    expect(wrapper.text()).toContain('history.pnl.insights.monthly_chart_title');
  });

  it('should hide bars and value scale and show the privacy placeholder when shouldShowAmount is false', () => {
    const wrapper = mountChart({
      byMonth: [makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('250') })],
      shouldShowAmount: false,
    });

    expect(wrapper.find('[data-testid="pnl-chart-private"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bars"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-chart-y-axis"]').exists()).toBe(false);
  });

  it('should switch to yearly button bars when spanning more than 24 months and emit select-year on click', async () => {
    const months: PnlBreakdownRow[] = Array.from({ length: 25 }, (_, idx) => {
      const year = 2023 + Math.floor(idx / 12);
      const month = String((idx % 12) + 1).padStart(2, '0');
      return makePnlBreakdownRow({ key: `${year}-${month}`, realizedPnl: BigNumber('10') });
    });

    const wrapper = mountChart({ byMonth: months });

    expect(wrapper.text()).toContain('history.pnl.insights.yearly_chart_title');
    expect(wrapper.find('[data-testid="pnl-chart-bar-2023"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bar-2025"]').exists()).toBe(true);

    const yearBar = wrapper.get('[data-testid="pnl-chart-bar-2024"]');
    const button = yearBar.get('button[data-testid="pnl-chart-bar-track"]');
    expect(button.attributes('type')).toBe('button');
    expect(yearBar.findComponent(RouterLinkStub).exists()).toBe(false);

    await button.trigger('click');
    expect(wrapper.emitted('select-year')).toEqual([['2024']]);
  });

  it('should format bar aria-labels with FiatDisplay rounding and currency symbol and show mixed-sign tooltips', async () => {
    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({
          key: '2025-01',
          numEvents: 3,
          realizedPnl: BigNumber('-200'),
          taxfreePnl: BigNumber('500'),
        }),
        makePnlBreakdownRow({
          key: '2025-02',
          numEvents: 1,
          realizedPnl: BigNumber('-42.067'),
          taxfreePnl: Zero,
        }),
      ],
      profitCurrency: 'USD',
    });

    const jan = wrapper.get('[data-testid="pnl-chart-bar-2025-01"]');
    const janTrack = jan.get('[data-testid="pnl-chart-bar-track"]');
    expect(janTrack.attributes('aria-label')).toBe('history.pnl.insights.bar_aria_label::+300.00 $, Jan 2025');
    expect(jan.find('[data-testid="pnl-bar-positive"]').exists()).toBe(true);

    await jan.trigger('mouseover');
    expect(jan.find('[data-testid="pnl-chart-tooltip-taxfree"]').exists()).toBe(true);
    expect(jan.get('[data-testid="pnl-chart-tooltip-total"]').text()).toContain('300');

    const feb = wrapper.get('[data-testid="pnl-chart-bar-2025-02"]');
    const febTrack = feb.get('[data-testid="pnl-chart-bar-track"]');
    expect(febTrack.attributes('aria-label')).toBe('history.pnl.insights.bar_aria_label::-42.06 $, Feb 2025');
    expect(feb.find('[data-testid="pnl-bar-negative"]').exists()).toBe(true);

    await feb.trigger('mouseover');
    expect(feb.find('[data-testid="pnl-chart-tooltip-taxfree"]').exists()).toBe(false);
    expect(feb.find('[data-testid="pnl-chart-tooltip-total"]').exists()).toBe(false);
  });

  it('should adapt the positive/negative track split, baseline position, and y-axis scale to the data range', () => {
    const allPositive = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('200') }),
        makePnlBreakdownRow({ key: '2025-03', realizedPnl: BigNumber('100') }),
      ],
    });
    expect(allPositive.find('[data-testid="pnl-chart-bar-2025-02"]').exists()).toBe(true);
    expect(allPositive.get('[data-testid="pnl-chart-bar-track"]').attributes('style')).toContain('100% 0%');
    expect(allPositive.get('[data-testid="pnl-chart-zero-baseline"]').classes()).toContain('bottom-0');
    expect(allPositive.get('[data-testid="pnl-chart-y-top"]').text()).toBe('200.00 $');
    expect(allPositive.get('[data-testid="pnl-chart-y-bottom"]').text()).toBe('0.00 $');
    expect(allPositive.find('[data-testid="pnl-chart-y-zero"]').exists()).toBe(false);

    const allNegative = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('-350') }),
      ],
      profitCurrency: 'EUR',
    });
    expect(allNegative.get('[data-testid="pnl-chart-bar-track"]').attributes('style')).toContain('0% 100%');
    expect(allNegative.get('[data-testid="pnl-chart-zero-baseline"]').classes()).toContain('top-0');
    expect(allNegative.get('[data-testid="pnl-chart-y-top"]').text()).toBe('0.00 €');
    expect(allNegative.get('[data-testid="pnl-chart-y-bottom"]').text()).toBe('-350.00 €');
    expect(allNegative.find('[data-testid="pnl-chart-y-zero"]').exists()).toBe(false);

    const mixed = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('1000') }),
        makePnlBreakdownRow({ key: '2025-02', realizedPnl: BigNumber('-500') }),
      ],
    });
    expect(mixed.get('[data-testid="pnl-chart-bar-track"]').attributes('style')).toContain('66.67% 33.33%');
    expect(mixed.get('[data-testid="pnl-chart-zero-baseline"]').attributes('style')).toContain('top: 66.67%');
    expect(mixed.get('[data-testid="pnl-chart-y-top"]').text()).toBe('1.0 k $');
    expect(mixed.get('[data-testid="pnl-chart-y-zero"]').text()).toBe('0.0 $');
    expect(mixed.get('[data-testid="pnl-chart-y-bottom"]').text()).toBe('-500.0 $');
  });

  it('should render centered zero baseline and single zero axis label for an all-zero series', () => {
    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: Zero, taxfreePnl: Zero }),
        makePnlBreakdownRow({ key: '2025-02', realizedPnl: Zero, taxfreePnl: Zero }),
      ],
    });

    expect(wrapper.find('[data-testid="pnl-chart-zero-baseline"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-chart-zero-baseline"]').attributes('style')).toContain('top: 50%');
    expect(wrapper.findAll('[data-testid="pnl-chart-bar-track"]')).toHaveLength(2);
    expect(wrapper.find('[data-testid="pnl-bar-positive"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-bar-negative"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-chart-y-zero"]').text()).toBe('0.00 $');
    expect(wrapper.find('[data-testid="pnl-chart-y-top"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-chart-y-bottom"]').exists()).toBe(false);
  });

  it('should render monthly bars as RouterLink drill-downs with clamped month timestamps and cost_basis overlay', () => {
    const clampedFrom = Math.floor(Date.UTC(2025, 0, 10) / 1000);
    const clampedTo = Math.floor(Date.UTC(2025, 1, 15) / 1000);

    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('100') }),
        makePnlBreakdownRow({ key: '2025-02', realizedPnl: BigNumber('-50') }),
      ],
      fromTimestamp: clampedFrom,
      toTimestamp: clampedTo,
    });

    const jan = wrapper.get('[data-testid="pnl-chart-bar-2025-01"]');
    const janLink = jan.getComponent(RouterLinkStub);
    expect(janLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        [HistoryEventFilterKeys.END]: String(Math.floor(Date.UTC(2025, 1, 1) / 1000) - 1),
        [HistoryEventFilterKeys.START]: String(clampedFrom),
        inclusiveEndSecond: 'true',
        overlay: OverlayMode.COST_BASIS,
      },
    });

    const feb = wrapper.get('[data-testid="pnl-chart-bar-2025-02"]');
    const febLink = feb.getComponent(RouterLinkStub);
    expect(febLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        [HistoryEventFilterKeys.END]: String(clampedTo),
        [HistoryEventFilterKeys.START]: String(Math.floor(Date.UTC(2025, 1, 1) / 1000)),
        inclusiveEndSecond: 'true',
        overlay: OverlayMode.COST_BASIS,
      },
    });
  });

  it('should keep fallback keys such as unknown as non-interactive div tracks', () => {
    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: 'unknown', realizedPnl: BigNumber('75') }),
      ],
    });

    const unknownBar = wrapper.get('[data-testid="pnl-chart-bar-unknown"]');
    const track = unknownBar.get('[data-testid="pnl-chart-bar-track"]');
    expect(track.element.tagName).toBe('DIV');
    expect(track.attributes('tabindex')).toBe('0');
    expect(track.attributes('role')).toBe('img');
    expect(unknownBar.findComponent(RouterLinkStub).exists()).toBe(false);
    expect(unknownBar.find('button').exists()).toBe(false);
  });

  it('should format chart axis and aria-label month names using the active i18n locale', () => {
    set(mockLocale, 'de');

    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-03', realizedPnl: BigNumber('100') }),
        makePnlBreakdownRow({ key: '2025-12', realizedPnl: BigNumber('50') }),
      ],
    });

    const expectedDecLabel = formatUtcMonth(new Date(Date.UTC(2025, 11, 1)), {
      locale: 'de',
      month: 'short',
      year: 'numeric',
    });
    const expectedDecShort = formatUtcMonth(new Date(Date.UTC(2025, 11, 1)), {
      locale: 'de',
      month: 'short',
    });
    const decTrack = wrapper.get('[data-testid="pnl-chart-bar-2025-12"] [data-testid="pnl-chart-bar-track"]');
    expect(decTrack.attributes('aria-label')).toContain(expectedDecLabel);
    expect(wrapper.get('[data-testid="pnl-chart-scroll-content"]').text()).toContain(expectedDecShort);
  });
});
