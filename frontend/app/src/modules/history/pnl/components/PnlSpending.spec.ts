import type { PnlReportSummary } from '@/modules/history/pnl/types';
import { BigNumber } from '@rotki/common';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import PnlSpending from '@/modules/history/pnl/components/PnlSpending.vue';

function mountSpending(spending: NonNullable<PnlReportSummary['spending']>): VueWrapper {
  return mount(PnlSpending, {
    global: {
      stubs: {
        AssetAmountDisplay: { props: ['amount', 'asset'], template: '<span>{{ amount }} {{ asset }}</span>' },
        AssetDetails: true,
        FiatDisplay: FiatDisplayStub,
      },
    },
    props: { currency: 'EUR', spending },
  });
}

const filter = { counterparties: ['gas'] };
const assets = [{ amount: new BigNumber('0.12'), asset: 'ETH' }];

describe('pnlSpending', () => {
  it('should show asset quantities and mark a partial fiat total only for filtered reports', async () => {
    const wrapper = mountSpending({ assets, priced: 1, unpriced: 1, value: new BigNumber('300') });
    expect(wrapper.find('[data-testid="pnl-spending"]').exists()).toBe(false);
    await wrapper.setProps({ filter });
    expect(wrapper.text()).toContain('0.12 ETH');
    const total = wrapper.get('[data-testid="pnl-spending-total"]');
    expect(total.get('[data-testid="fiat-display"]').text()).toBe('300');
    expect(total.text()).toContain('history.pnl.spending.unpriced::1');
    expect(wrapper.find('[data-testid="pnl-spending-toggle"]').exists()).toBe(false);
  });

  it('should distinguish missing prices from a known zero total', async () => {
    const value = new BigNumber(0);
    const wrapper = mountSpending({ assets, priced: 0, unpriced: 1, value });
    await wrapper.setProps({ filter });
    const total = wrapper.get('[data-testid="pnl-spending-total"]');
    expect(total.text()).toContain('history.pnl.spending.no_prices');
    expect(total.text()).toContain('common.unknown');
    expect(total.find('[data-testid="fiat-display"]').exists()).toBe(false);
    await wrapper.setProps({ spending: { assets, priced: 1, unpriced: 0, value } });
    expect(total.text()).toBe('0');
  });

  it('should preview three assets and allow the entire list to expand and collapse', async () => {
    const wrapper = mountSpending({
      assets: Array.from({ length: 100 }, (_, i) => ({ amount: new BigNumber(1), asset: `asset-${i}` })),
      priced: 100,
      unpriced: 0,
      value: new BigNumber(300),
    });
    await wrapper.setProps({ filter });
    const toggle = wrapper.get('[data-testid="pnl-spending-toggle"]');
    const rows = (): number => wrapper.findAll('[data-testid="pnl-spending-asset"]').length;
    expect(rows()).toBe(3);
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(toggle.text()).toBe('account_balances.show_all_assets::100');
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(rows()).toBe(100);
    expect(wrapper.text()).toContain('1 asset-99');
    await toggle.trigger('click');
    expect(rows()).toBe(3);
  });
});
