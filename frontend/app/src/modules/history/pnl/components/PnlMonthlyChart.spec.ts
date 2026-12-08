import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import PnlMonthlyChart from '@/modules/history/pnl/components/PnlMonthlyChart.vue';

function mountChart(props: Partial<InstanceType<typeof PnlMonthlyChart>['$props']> = {}): VueWrapper {
  return mount(PnlMonthlyChart, {
    global: {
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
  it('should render the empty state when there are no monthly buckets', () => {
    const wrapper = mountChart({ byMonth: [] });

    expect(wrapper.find('[data-testid="pnl-chart-empty"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bars"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('history.pnl.insights.monthly_chart_title');
  });

  it('should hide bars and show the privacy placeholder when shouldShowAmount is false', () => {
    const wrapper = mountChart({
      byMonth: [makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('250') })],
      shouldShowAmount: false,
    });

    expect(wrapper.find('[data-testid="pnl-chart-private"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bars"]').exists()).toBe(false);
  });

  it('should switch to the yearly chart title when spanning more than 24 months', () => {
    const months: PnlBreakdownRow[] = Array.from({ length: 25 }, (_, idx) => {
      const year = 2023 + Math.floor(idx / 12);
      const month = String((idx % 12) + 1).padStart(2, '0');
      return makePnlBreakdownRow({ key: `${year}-${month}`, realizedPnl: BigNumber('10') });
    });

    const wrapper = mountChart({ byMonth: months });

    expect(wrapper.text()).toContain('history.pnl.insights.yearly_chart_title');
    expect(wrapper.find('[data-testid="pnl-chart-bar-2023"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bar-2024"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-bar-2025"]').exists()).toBe(true);
  });

  it('should render keyboard-focusable bar tracks with accessible labels and mixed-sign net total tooltips', async () => {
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
          realizedPnl: BigNumber('-150'),
          taxfreePnl: Zero,
        }),
      ],
      profitCurrency: 'EUR',
    });

    const jan = wrapper.get('[data-testid="pnl-chart-bar-2025-01"]');
    const janTrack = jan.get('[data-testid="pnl-chart-bar-track"]');
    expect(janTrack.attributes('aria-label')).toBe('history.pnl.insights.bar_aria_label::+300.00 EUR, Jan 2025');
    expect(jan.find('[data-testid="pnl-bar-positive"]').exists()).toBe(true);

    await jan.trigger('mouseover');
    expect(jan.find('[data-testid="pnl-chart-tooltip-taxfree"]').exists()).toBe(true);
    expect(jan.get('[data-testid="pnl-chart-tooltip-total"]').text()).toContain('300');

    const feb = wrapper.get('[data-testid="pnl-chart-bar-2025-02"]');
    const febTrack = feb.get('[data-testid="pnl-chart-bar-track"]');
    expect(febTrack.attributes('aria-label')).toBe('history.pnl.insights.bar_aria_label::-150.00 EUR, Feb 2025');
    expect(feb.find('[data-testid="pnl-bar-negative"]').exists()).toBe(true);

    await feb.trigger('mouseover');
    expect(feb.find('[data-testid="pnl-chart-tooltip-taxfree"]').exists()).toBe(false);
    expect(feb.find('[data-testid="pnl-chart-tooltip-total"]').exists()).toBe(false);
  });

  it('should render zero-baseline tracks without positive or negative bars for an all-zero series', () => {
    const wrapper = mountChart({
      byMonth: [
        makePnlBreakdownRow({ key: '2025-01', realizedPnl: Zero, taxfreePnl: Zero }),
        makePnlBreakdownRow({ key: '2025-02', realizedPnl: Zero, taxfreePnl: Zero }),
      ],
    });

    expect(wrapper.find('[data-testid="pnl-chart-zero-baseline"]').exists()).toBe(true);
    expect(wrapper.findAll('[data-testid="pnl-chart-bar-track"]')).toHaveLength(2);
    expect(wrapper.find('[data-testid="pnl-bar-positive"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-bar-negative"]').exists()).toBe(false);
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
        overlay: OverlayMode.COST_BASIS,
      },
    });
    expect(janLink.classes()).toContain('cursor-pointer');

    const feb = wrapper.get('[data-testid="pnl-chart-bar-2025-02"]');
    const febLink = feb.getComponent(RouterLinkStub);
    expect(febLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        [HistoryEventFilterKeys.END]: String(clampedTo),
        [HistoryEventFilterKeys.START]: String(Math.floor(Date.UTC(2025, 1, 1) / 1000)),
        overlay: OverlayMode.COST_BASIS,
      },
    });
  });

  it('should render yearly bars as buttons that emit select-year when clicked', async () => {
    const months: PnlBreakdownRow[] = Array.from({ length: 25 }, (_, idx) => {
      const year = 2023 + Math.floor(idx / 12);
      const month = String((idx % 12) + 1).padStart(2, '0');
      return makePnlBreakdownRow({ key: `${year}-${month}`, realizedPnl: BigNumber('10') });
    });

    const wrapper = mountChart({ byMonth: months });

    const yearBar = wrapper.get('[data-testid="pnl-chart-bar-2024"]');
    const button = yearBar.get('button[data-testid="pnl-chart-bar-track"]');
    expect(button.attributes('type')).toBe('button');
    expect(button.classes()).toContain('cursor-pointer');
    expect(yearBar.findComponent(RouterLinkStub).exists()).toBe(false);

    await button.trigger('click');
    expect(wrapper.emitted('select-year')).toEqual([['2024']]);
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
});
