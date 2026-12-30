import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import CostBasisSpendDetails from '@/modules/history/cost-basis/CostBasisSpendDetails.vue';
import { CostBasisDirection, type CostBasisLot, type CostBasisSpend } from '@/modules/history/cost-basis/types';

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: vi.fn(() => ({ getChainName: (location: string): string => `name of ${location}` })),
}));

const shouldShowAmount = ref<boolean>(true);
vi.mock('@/modules/settings/use-setting', () => ({ useSetting: vi.fn(() => shouldShowAmount) }));

const stubs = {
  AssetAmountDisplay: { props: ['amount'], template: '<span class="amount">{{ amount.toString() }}</span>' },
  BucketAccount: { props: ['account', 'location'], template: '<span class="account" :data-location="location">{{ account }}</span>' },
  CostBasisBucketLabel: { template: '<div class="bucket" />' },
  DateDisplay: { props: ['timestamp'], template: '<span class="date">{{ timestamp }}</span>' },
  FiatDisplay: { props: ['value', 'pnl', 'format'], template: '<span class="fiat" :data-pnl="pnl" :data-decimals="format?.decimals" :data-no-mark="format?.noRoundingMark">{{ value.toString() }}</span>' },
  LocationIcon: { props: ['item'], template: '<span class="location">{{ item }}</span>' },
  RouterLink: { props: ['to'], template: '<a :data-group="to.query.targetGroupIdentifier" :data-accounting-event="to.query.highlightedAccountingEvent" :data-overlay="to.query.overlay"><slot /></a>' },
  RuiChip: { template: '<span><slot /></span>' },
  RuiDivider: true,
  RuiIcon: true,
};

const lot: CostBasisLot = {
  acquiredAt: 1000,
  acquisition: { groupIdentifier: '0xgroup', identifier: 12, location: 'ethereum', locationLabel: '0xA', timestamp: 1_000_000 },
  amount: bigNumberify('0.5'),
  basisPerUnit: bigNumberify('1000'),
  lotId: '12',
  taxable: true,
};

function mountDetails(overrides: Partial<CostBasisSpend> = {}, amount = bigNumberify('0.5')): VueWrapper {
  const entry: CostBasisSpend = {
    asset: 'ETH',
    basisRemaining: bigNumberify('250'),
    basisRemoved: bigNumberify('500'),
    direction: CostBasisDirection.SPEND,
    location: 'ethereum',
    locationLabel: '0xA',
    lots: [lot],
    method: 'fifo',
    proceeds: bigNumberify('900'),
    protocol: null,
    realizedPnl: bigNumberify('400'),
    taxfreePnl: bigNumberify('0'),
    ...overrides,
  };
  return mount(CostBasisSpendDetails, { global: { stubs }, props: { amount, entry } });
}

function figure(wrapper: VueWrapper, key: string): string | undefined {
  const row = wrapper.find(`[data-testid=cost-basis-${key}] .fiat`);
  return row.exists() ? row.text() : undefined;
}

describe('costBasisSpendDetails.vue', () => {
  beforeEach(() => {
    set(shouldShowAmount, true);
  });

  it('should explain the portfolio allocation separately from the net sale and omit individual lots', () => {
    const wrapper = mountDetails({
      basisRemaining: bigNumberify('625'),
      basisRemoved: bigNumberify('375'),
      grossProceeds: bigNumberify('450'),
      method: 'france',
      portfolioValue: bigNumberify('1200'),
      proceeds: bigNumberify('440'),
      realizedPnl: bigNumberify('65'),
    });
    expect(figure(wrapper, 'portfolio-value')).toBe('1200');
    expect(figure(wrapper, 'gross-proceeds')).toBe('450');
    expect(figure(wrapper, 'proceeds')).toBe('440');
    expect(figure(wrapper, 'cost-value')).toBe('375');
    expect(figure(wrapper, 'remaining')).toBe('625');
    expect(figure(wrapper, 'gain')).toBe('65');
    expect(wrapper.find('[data-testid=cost-basis-lots]').exists()).toBe(false);
  });

  it('should identify unpriced and deferred French transactions without showing a spurious gain', () => {
    const unpriced = mountDetails({ basisRemaining: null, basisRemoved: null, method: 'france', portfolioValue: null, realizedPnl: null });
    expect(unpriced.text()).toContain('cost_basis_overlay.unpriced_portfolio');
    expect(figure(unpriced, 'gain')).toBeUndefined();
    expect(figure(unpriced, 'cost-value')).toBeUndefined();
    const deferred = mountDetails({ method: 'france', proceeds: null, realizedPnl: bigNumberify('0') });
    expect(deferred.text()).toBe('cost_basis_overlay.source.deferred');
  });

  it('should show a standalone French expense without treating the inventory cost as an allocation', () => {
    const expense = mountDetails({ method: 'france', proceeds: bigNumberify('10'), realizedPnl: bigNumberify('-10') });
    expect(figure(expense, 'gain')).toBe('-10');
    expect(figure(expense, 'cost-value')).toBeUndefined();
    expect(figure(expense, 'remaining')).toBeUndefined();
    expect(figure(expense, 'proceeds')).toBeUndefined();
  });

  it('should show a gift allocation without cash proceeds and explain an unpriced gift', () => {
    const gift = mountDetails({
      basisRemaining: bigNumberify('500'),
      grossProceeds: bigNumberify('600'),
      method: 'france',
      portfolioValue: bigNumberify('1200'),
      proceeds: null,
      realizedPnl: bigNumberify('0'),
    });
    expect(gift.text()).toContain('cost_basis_overlay.gift_value');
    expect(figure(gift, 'gross-proceeds')).toBe('600');
    expect(figure(gift, 'cost-value')).toBe('500');
    expect(figure(gift, 'proceeds')).toBeUndefined();
    const unpriced = mountDetails({
      basisRemaining: null,
      basisRemoved: null,
      method: 'france',
      proceeds: null,
      realizedPnl: bigNumberify('0'),
    });
    expect(unpriced.text()).toContain('cost_basis_overlay.unpriced_portfolio');
    expect(unpriced.text()).not.toContain('cost_basis_overlay.source.deferred');
  });

  it('should show a holding term only for classified lots', () => {
    const wrapper = mountDetails({ lots: [lot, { ...lot, holdingPeriod: 'long_term', lotId: '13' }] });
    const terms = wrapper.findAll('[data-testid="cost-basis-lot-term"]');
    expect(terms.map(term => term.text())).toEqual(['history.pnl.holding_period.long_term']);
  });

  it('should show the proceeds, cost value, cost basis per unit and taxable gain of a disposal', () => {
    const wrapper = mountDetails();
    expect(figure(wrapper, 'proceeds')).toBe('900');
    expect(figure(wrapper, 'basis')).toBe('1000');
    expect(figure(wrapper, 'cost-value')).toBe('500');
    expect(figure(wrapper, 'gain')).toBe('400');
    expect(figure(wrapper, 'remaining')).toBeUndefined();
    expect(wrapper.get('[data-testid=cost-basis-gain] .fiat').attributes('data-pnl')).toBeDefined();
    expect(wrapper.get('[data-testid=cost-basis-cost-value] .fiat').attributes('data-pnl')).toBeUndefined();
    wrapper.findAll('.fiat').forEach((fiat) => {
      expect(fiat.attributes('data-decimals')).toBe('2');
      expect(fiat.attributes('data-no-mark')).toBe('true');
    });
  });

  it('should weight the cost basis per unit across multiple lots', () => {
    const secondLot: CostBasisLot = { ...lot, acquiredAt: 2000, amount: bigNumberify('1.5'), basisPerUnit: bigNumberify('2000'), lotId: '13' };
    const wrapper = mountDetails({ basisRemoved: bigNumberify('3500'), lots: [lot, secondLot] }, bigNumberify('2'));
    expect(figure(wrapper, 'basis')).toBe('1750');
    expect(figure(wrapper, 'cost-value')).toBe('3500');
  });

  it('should leave the tax free gain out when there is none and show it when there is', () => {
    expect(figure(mountDetails(), 'taxfree-gain')).toBeUndefined();
    expect(figure(mountDetails({ taxfreePnl: null }), 'taxfree-gain')).toBeUndefined();
    expect(figure(mountDetails({ taxfreePnl: bigNumberify('60') }), 'taxfree-gain')).toBe('60');
  });

  it('should show no gain for a move between own accounts or an unpriced spend', () => {
    const transfer = mountDetails({ proceeds: null, realizedPnl: bigNumberify('0'), taxfreePnl: null });
    expect(figure(transfer, 'gain')).toBeUndefined();
    expect(figure(transfer, 'proceeds')).toBeUndefined();
    expect(figure(transfer, 'basis')).toBe('1000');
    expect(figure(transfer, 'cost-value')).toBe('500');

    const unpriced = mountDetails({ proceeds: null, realizedPnl: null, taxfreePnl: null });
    expect(figure(unpriced, 'gain')).toBeUndefined();
    expect(figure(unpriced, 'basis')).toBe('1000');
    expect(figure(unpriced, 'cost-value')).toBe('500');
    expect(figure(mountDetails({ realizedPnl: null }), 'gain')).toBeUndefined();
  });

  it('should list each lot with its acquisition date, amount and basis per unit', () => {
    const wrapper = mountDetails({ lots: [lot, { ...lot, acquiredAt: 2000, amount: bigNumberify('2'), basisPerUnit: bigNumberify('30'), lotId: '13' }] });
    const lots = wrapper.findAll('[data-testid=cost-basis-lot]');
    expect(lots.map(row => row.get('.date').text())).toEqual(['1000', '2000']);
    expect(lots.map(row => row.get('.amount').text())).toEqual(['0.5', '2']);
    expect(lots.map(row => row.get('.fiat').text())).toEqual(['1000', '30']);
  });

  it('should link a lot to the event group that acquired it with this overlay on, without setting a divergence highlight, and not link one whose event is gone', () => {
    const wrapper = mountDetails({ lots: [lot, { ...lot, acquisition: null, lotId: '99' }] });
    const links = wrapper.findAll('[data-testid=cost-basis-lot-link]');
    expect(links).toHaveLength(1);
    expect(links[0].attributes()).toMatchObject({ 'data-group': '0xgroup', 'data-overlay': 'cost_basis' });
    expect(links[0].attributes('data-accounting-event')).toBeUndefined();
  });

  it('should blur the name of the acquisition location in privacy mode', async () => {
    const wrapper = mountDetails();
    const name = wrapper.get('[data-testid=cost-basis-lot-location]');
    expect(name.text()).toBe('name of ethereum');
    expect(name.classes()).not.toContain('blur');
    set(shouldShowAmount, false);
    await nextTick();
    expect(name.classes()).toContain('blur');
  });

  it('should show where each lot was acquired rather than where it was spent', () => {
    const wrapper = mountDetails({
      lots: [lot, { ...lot, acquisition: { groupIdentifier: 'kraken-1', identifier: 13, location: 'kraken', locationLabel: null, timestamp: 2_000_000 }, lotId: '13' }],
      location: 'optimism',
      locationLabel: '0xB',
    });
    const origins = wrapper.findAll('[data-testid=cost-basis-lot-origin]');
    expect(origins.map(origin => origin.get('.location').text())).toEqual(['ethereum', 'kraken']);
    expect(origins.map(origin => origin.text())).toEqual([expect.stringContaining('name of ethereum'), expect.stringContaining('name of kraken')]);
    expect(origins[0].get('.account').text()).toBe('0xA');
    expect(origins[0].get('.account').attributes('data-location')).toBe('ethereum');
    expect(origins[1].find('.account').exists()).toBe(false);
  });

  it('should show no origin for a lot whose acquiring event is gone', () => {
    const wrapper = mountDetails({ lots: [{ ...lot, acquisition: null }] });
    expect(wrapper.findAll('[data-testid=cost-basis-lot]')).toHaveLength(1);
    expect(wrapper.find('[data-testid=cost-basis-lot-origin]').exists()).toBe(false);
  });

  it('should mark only the lots held past the tax free period', () => {
    const wrapper = mountDetails({ lots: [lot, { ...lot, lotId: '13', taxable: false }] });
    expect(wrapper.findAll('[data-testid=cost-basis-lot]').map(row => row.find('[data-testid=cost-basis-lot-taxfree]').exists())).toEqual([false, true]);
  });

  it('should separate a deferred Canadian loss from taxable PnL and hide individual lots', () => {
    const wrapper = mountDetails({
      method: 'canada',
      proceeds: bigNumberify('400'),
      realizedPnl: bigNumberify('-60'),
      superficialLoss: bigNumberify('40'),
    });
    expect(figure(wrapper, 'cost-value')).toBe('500');
    expect(figure(wrapper, 'gain')).toBe('-60');
    expect(figure(wrapper, 'superficial-loss')).toBe('40');
    expect(wrapper.find('[data-testid=cost-basis-lots]').exists()).toBe(false);
    expect(figure(mountDetails({ method: 'canada', superficialLoss: bigNumberify('0') }), 'superficial-loss')).toBeUndefined();
  });

  it('should hide the lots section for the average cost basis method', () => {
    expect(mountDetails().find('[data-testid=cost-basis-lots]').exists()).toBe(true);
    expect(mountDetails({ method: 'acb' }).find('[data-testid=cost-basis-lots]').exists()).toBe(false);
    expect(mountDetails({ method: 'acb' }).findAll('[data-testid=cost-basis-lot]')).toHaveLength(0);
  });

  it('should say that nothing is known about the acquisition when no lot was found', () => {
    expect(mountDetails().find('[data-testid=cost-basis-no-lots]').exists()).toBe(false);
    expect(mountDetails({ basisRemoved: bigNumberify('0'), lots: [] }).find('[data-testid=cost-basis-no-lots]').exists()).toBe(true);
  });
});
