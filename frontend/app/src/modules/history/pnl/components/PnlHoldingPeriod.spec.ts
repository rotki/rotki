import { BigNumber } from '@rotki/common';
import { makePnlBreakdownRow, makePnlSettings, makePnlSummary } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import PnlHoldingPeriod from '@/modules/history/pnl/components/PnlHoldingPeriod.vue';
import { createRuiPlugin } from '@/plugins/rui';

describe('capital gains by holding period', () => {
  it('should hide absent breakdowns and display the report threshold, gains, losses and unknown lots', async () => {
    const wrapper = mount(PnlHoldingPeriod, {
      global: { plugins: [createRuiPlugin({})], stubs: { FiatDisplay: FiatDisplayStub } },
      props: { summary: makePnlSummary() },
    });
    expect(wrapper.find('[data-testid="pnl-holding-period"]').exists()).toBe(false);

    const row = makePnlBreakdownRow({ key: 'short_term' });
    const summary = makePnlSummary({
      settings: makePnlSettings({ holdingPeriodEnabled: true, holdingPeriodLength: 12, holdingPeriodUnit: 'months' }),
    });
    summary.breakdowns.byHoldingPeriod = [
      { ...row, key: 'short_term', totalPnl: new BigNumber('-500') },
      { ...row, key: 'long_term', totalPnl: new BigNumber('2345') },
      { ...row, key: 'unclassified' },
    ];
    await wrapper.setProps({ summary });
    const text = wrapper.get('[data-testid="pnl-holding-period"]').text();
    expect(text).toContain('history.pnl.holding_period.months::12');
    expect(text).toContain('history.pnl.holding_period.short_term');
    expect(text).toContain('-500');
    expect(text).toContain('history.pnl.holding_period.long_term');
    expect(text).toContain('2345');
    expect(text).toContain('history.pnl.holding_period.unclassified');
  });
});
