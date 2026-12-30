import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, type VNodeChild } from 'vue';
import PnlPeriodBar from '@/modules/history/pnl/components/PnlPeriodBar.vue';
import { ALL_TIME_YEAR, CUSTOM_YEAR, CustomRangeError } from '@/modules/history/pnl/pnl-period';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const DateTimeRangePickerStub = defineComponent({
  name: 'DateTimeRangePicker',
  props: {
    allowEmpty: { default: false, type: Boolean },
    end: { default: undefined, type: Number },
    start: { default: undefined, type: Number },
    startErrorMessages: { default: () => [], type: Array },
  },
  template: '<div data-testid="date-range-picker-stub" />',
});

const RuiMenuStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiMenu',
  setup(_, { slots }): () => VNodeChild {
    return () => [slots.activator?.({ attrs: {} }), slots.default?.()];
  },
});

describe('pnl period bar', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2025-05-15T12:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function mountBar(props: Partial<InstanceType<typeof PnlPeriodBar>['$props']> = {}): VueWrapper {
    return mount(PnlPeriodBar, {
      global: {
        stubs: {
          DateTimeRangePicker: DateTimeRangePickerStub,
          PnlFilters: true,
          RuiMenu: RuiMenuStub,
        },
      },
      props: {
        method: CostBasisMethod.FIFO,
        profitCurrency: 'USD',
        quarter: Quarter.ALL,
        utcRangeLabel: 'Jan 1, 2025 – Dec 31, 2025 · UTC',
        year: '2025',
        ...props,
      },
    });
  }

  it('should use the country name in the French report summary', () => {
    const wrapper = mountBar({ method: CostBasisMethod.FRANCE, profitCurrency: 'EUR' });
    expect(wrapper.get('[data-testid=pnl-period-summary]').text()).toContain('account_settings.cost_basis_method_settings.france · EUR');
  });

  it('should name Canada in the period summary', () => {
    const wrapper = mountBar({ method: CostBasisMethod.CANADA });
    expect(wrapper.get('[data-testid="pnl-period-summary"]').text()).toContain('account_settings.cost_basis_method_settings.canada.name · USD');
  });

  it('should render recent and older years and the period summary', () => {
    const wrapper = mountBar();
    for (const y of ['2025', '2024', '2023', '2022'])
      expect(wrapper.find(`[data-testid="pnl-year-${y}"]`).exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-older-year-2021"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-period-summary"]').text()).toContain('Jan 1, 2025 – Dec 31, 2025 · UTC · FIFO · USD');

    expect(mountBar({ walletBased: true }).text()).toContain('history.pnl.cost_basis.wallet');
    expect(mountBar({ walletBased: false }).text()).toContain('history.pnl.cost_basis.global');
    const withoutMethod = mountBar({ method: undefined, profitCurrency: undefined });
    expect(withoutMethod.get('[data-testid="pnl-period-summary"]').text()).not.toContain('FIFO');
  });

  it('should disable future quarters for the current year and enable all quarters for past years', () => {
    const current = mountBar({ year: '2025' });
    expect(current.get('[data-testid="pnl-quarter-q1"]').attributes('disabled')).toBeUndefined();
    expect(current.get('[data-testid="pnl-quarter-q2"]').attributes('disabled')).toBeUndefined();
    expect(current.get('[data-testid="pnl-quarter-q3"]').attributes('disabled')).toBeDefined();
    expect(current.get('[data-testid="pnl-quarter-q4"]').attributes('disabled')).toBeDefined();

    const past = mountBar({ year: '2024' });
    expect(past.get('[data-testid="pnl-quarter-q4"]').attributes('disabled')).toBeUndefined();
  });

  it('should emit year and quarter updates when selecting recent years, older years, All time, or quarters', async () => {
    const wrapper = mountBar();

    await wrapper.get('[data-testid="pnl-year-2024"]').trigger('click');
    expect(wrapper.emitted('update:year')?.[0]).toEqual(['2024']);

    await wrapper.get('[data-testid="pnl-quarter-q1"]').trigger('click');
    expect(wrapper.emitted('update:quarter')?.[0]).toEqual([Quarter.Q1]);

    await wrapper.get('[data-testid="pnl-older-year-2019"]').trigger('click');
    expect(wrapper.emitted('update:year')?.[1]).toEqual(['2019']);

    await wrapper.get('[data-testid="pnl-period-all-time"]').trigger('click');
    expect(wrapper.emitted('update:year')?.[2]).toEqual([ALL_TIME_YEAR]);
  });

  it('should keep the period when the Older button only opens its menu', async () => {
    const wrapper = mountBar();
    await wrapper.get('[data-testid="pnl-period-older"]').trigger('click');
    expect(wrapper.emitted('update:year')).toBeUndefined();
  });

  it('should show custom range picker only in Custom mode and hide quarters in All time / Custom', () => {
    const standard = mountBar({ year: '2025' });
    expect(standard.find('[data-testid="pnl-period-quarters"]').exists()).toBe(true);
    expect(standard.find('[data-testid="pnl-custom-range-picker"]').exists()).toBe(false);

    const allTime = mountBar({ utcRangeLabel: null, year: ALL_TIME_YEAR });
    expect(allTime.find('[data-testid="pnl-period-quarters"]').exists()).toBe(false);
    expect(allTime.find('[data-testid="pnl-custom-range-picker"]').exists()).toBe(false);
    expect(allTime.get('[data-testid="pnl-period-summary"]').text()).toContain('history.pnl.period.all_time_utc');

    const custom = mountBar({ year: CUSTOM_YEAR });
    expect(custom.find('[data-testid="pnl-period-quarters"]').exists()).toBe(false);
    expect(custom.find('[data-testid="pnl-custom-range-picker"]').exists()).toBe(true);
    expect(custom.get('[data-testid="pnl-custom-range-utc-hint"]').text()).toContain('history.pnl.period.custom_utc_hint');
    expect(custom.getComponent(DateTimeRangePickerStub).props('allowEmpty')).toBe(true);
  });

  it('should leave the range out of the summary and pass start validation errors when customRangeError is set', () => {
    const inverted = mountBar({ customRangeError: CustomRangeError.INVERTED, year: CUSTOM_YEAR });
    expect(inverted.get('[data-testid="pnl-period-summary"]').text()).not.toContain('UTC');
    expect(inverted.getComponent(DateTimeRangePickerStub).props('startErrorMessages')).toEqual([
      'generate.validation.end_after_start',
    ]);

    const futureStart = mountBar({ customRangeError: CustomRangeError.START_IN_FUTURE, year: CUSTOM_YEAR });
    expect(futureStart.get('[data-testid="pnl-period-summary"]').text()).not.toContain('UTC');
    expect(futureStart.getComponent(DateTimeRangePickerStub).props('startErrorMessages')).toEqual([
      'history.pnl.period.start_in_future',
    ]);
  });

  it('should expose aria-pressed on the active year, quarter, and range mode buttons', () => {
    const yearView = mountBar({ quarter: Quarter.Q2, year: '2025' });
    expect(yearView.get('[data-testid="pnl-year-2025"]').attributes('aria-pressed')).toBe('true');
    expect(yearView.get('[data-testid="pnl-year-2024"]').attributes('aria-pressed')).toBe('false');
    expect(yearView.get('[data-testid="pnl-period-all-time"]').attributes('aria-pressed')).toBe('false');
    expect(yearView.get('[data-testid="pnl-period-custom"]').attributes('aria-pressed')).toBe('false');
    expect(yearView.get('[data-testid="pnl-quarter-q2"]').attributes('aria-pressed')).toBe('true');
    expect(yearView.get('[data-testid="pnl-quarter-all"]').attributes('aria-pressed')).toBe('false');

    const olderView = mountBar({ year: '2019' });
    expect(olderView.get('[data-testid="pnl-year-2025"]').attributes('aria-pressed')).toBe('false');
    expect(olderView.get('[data-testid="pnl-older-year-2019"]').attributes('aria-pressed')).toBe('true');
    expect(olderView.get('[data-testid="pnl-older-year-2018"]').attributes('aria-pressed')).toBe('false');

    expect(olderView.get('[data-testid="pnl-period-older"]').text()).toContain('2019');
    expect(olderView.get('[data-testid="pnl-period-older"]').attributes('data-active')).toBeDefined();

    const allTimeView = mountBar({ utcRangeLabel: null, year: ALL_TIME_YEAR });
    expect(allTimeView.get('[data-testid="pnl-period-all-time"]').attributes('aria-pressed')).toBe('true');
    expect(allTimeView.get('[data-testid="pnl-period-custom"]').attributes('aria-pressed')).toBe('false');

    const customView = mountBar({ year: CUSTOM_YEAR });
    expect(customView.get('[data-testid="pnl-period-custom"]').attributes('aria-pressed')).toBe('true');
    expect(customView.get('[data-testid="pnl-period-all-time"]').attributes('aria-pressed')).toBe('false');
  });
});
