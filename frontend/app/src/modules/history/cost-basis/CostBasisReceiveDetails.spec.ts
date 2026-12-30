import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import CostBasisReceiveDetails from '@/modules/history/cost-basis/CostBasisReceiveDetails.vue';
import { CostBasisDirection, type CostBasisReceive } from '@/modules/history/cost-basis/types';

const stubs = {
  CostBasisBucketLabel: { template: '<div class="bucket" />' },
  FiatDisplay: { props: ['value', 'format'], template: '<span class="fiat" :data-decimals="format?.decimals" :data-no-mark="format?.noRoundingMark">{{ value.toString() }}</span>' },
  RuiIcon: true,
};

function mountDetails(basisSource: string, amount = bigNumberify('2'), overrides: Partial<CostBasisReceive> = {}): VueWrapper {
  const entry: CostBasisReceive = {
    asset: 'ETH',
    basisPerUnit: bigNumberify('1234.5'),
    basisSource,
    direction: CostBasisDirection.RECEIVE,
    location: 'ethereum',
    locationLabel: '0xA',
    lotIds: ['1'],
    method: 'fifo',
    protocol: null,
    ...overrides,
  };
  return mount(CostBasisReceiveDetails, { global: { stubs }, props: { amount, entry } });
}

describe('costBasisReceiveDetails.vue', () => {
  it('should show the cost basis per unit and cost value for what was received', () => {
    const wrapper = mountDetails('price_oracle');
    expect(wrapper.get('[data-testid=cost-basis-per-unit]').text()).toBe('1234.5');
    expect(wrapper.get('[data-testid=cost-basis-cost-value]').text()).toBe('2469');
    wrapper.findAll('.fiat').forEach((fiat) => {
      expect(fiat.attributes('data-decimals')).toBe('2');
      expect(fiat.attributes('data-no-mark')).toBe('true');
    });
  });

  it('should show only the addition to the French portfolio for a withdrawal with a reward', () => {
    const wrapper = mountDetails('price_oracle', bigNumberify('5'), { method: 'france', portfolioCostAdded: bigNumberify('10') });
    expect(wrapper.text()).toContain('cost_basis_overlay.portfolio_cost_added');
    expect(wrapper.get('[data-testid=cost-basis-cost-value]').text()).toBe('10');
    expect(wrapper.find('[data-testid=cost-basis-per-unit]').exists()).toBe(false);
  });

  it('should explain French deferrals and missing acquisition costs', () => {
    const unpriced = mountDetails('zero_cost', bigNumberify('2'), { method: 'france' });
    expect(unpriced.text()).toBe('cost_basis_overlay.unpriced_portfolio');
    expect(unpriced.find('[data-testid=cost-basis-cost-value]').exists()).toBe(false);
    const transfer = mountDetails('transfer_in', bigNumberify('2'), { method: 'france' });
    expect(transfer.get('[data-testid=cost-basis-source]').text()).toBe('cost_basis_overlay.source.deferred');
    expect(transfer.find('[data-testid=cost-basis-cost-value]').exists()).toBe(false);
    expect(transfer.find('[data-testid=cost-basis-per-unit]').exists()).toBe(false);
  });

  it('should add the Canadian loss once to the cost of the replacement units', () => {
    const wrapper = mountDetails('event_amount', bigNumberify('2'), {
      method: 'canada',
      superficialLoss: bigNumberify('40'),
    });
    expect(wrapper.get('[data-testid=cost-basis-superficial-loss-added]').text()).toBe('40');
    expect(wrapper.get('[data-testid=cost-basis-cost-value]').text()).toBe('2509');
    expect(wrapper.get('[data-testid=cost-basis-per-unit]').text()).toBe('1254.5');
    expect(wrapper.get('[data-testid=cost-basis-source]').text()).toBe('cost_basis_overlay.source.superficial_loss');
  });

  it.each([
    ['event_amount', 'cost_basis_overlay.source.event_amount'],
    ['price_oracle', 'cost_basis_overlay.source.price_oracle'],
    ['transfer_in', 'cost_basis_overlay.source.transfer_in'],
    ['zero_cost', 'cost_basis_overlay.source.zero_cost'],
    ['free_acquisition', 'cost_basis_overlay.source.free_acquisition'],
    ['something_new', 'something_new'],
  ])('should explain a basis from %s', (basisSource, explanation) => {
    expect(mountDetails(basisSource).get('[data-testid=cost-basis-source]').text()).toBe(explanation);
  });
});
