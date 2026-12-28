import { BigNumber } from '@rotki/common';
import { makePnlAppliedRule } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import PnlTransfersNote from '@/modules/history/pnl/components/PnlTransfersNote.vue';
import { type PnlAppliedRule, PnlRuleScope } from '@/modules/history/pnl/types';

const receive = makePnlAppliedRule({
  eventSubtype: 'none',
  eventType: 'receive',
  identifier: 1,
  matchedEvents: 24,
  pnlImpact: BigNumber('361299'),
});

function mountNote(appliedRules: PnlAppliedRule[], totalPnl: BigNumber = BigNumber('400000')): VueWrapper {
  return mount(PnlTransfersNote, {
    global: { stubs: { FiatDisplay: FiatDisplayStub, RouterLink: RouterLinkStub } },
    props: { appliedRules, filter: { fromTimestamp: 1, toTimestamp: 2 }, profitCurrency: 'EUR', totalPnl },
  });
}

describe('pnlTransfersNote', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should say what plain receives and sends added to the report', () => {
    const spend = { ...receive, eventType: 'spend', identifier: 2, matchedEvents: 3, pnlImpact: BigNumber('-500') };
    const wrapper = mountNote([receive, spend]);

    expect(wrapper.get('[data-testid="pnl-transfers-receives"]').text()).toContain('history.pnl.transfers.receives::24');
    expect(wrapper.get('[data-testid="pnl-transfers-receives"]').text()).toContain('361299');
    expect(wrapper.get('[data-testid="pnl-transfers-spends"]').text()).toContain('-500');
    expect(wrapper.findAllComponents(RouterLinkStub)[0].props('to')).toMatchObject({
      query: { eventSubtypes: 'none', eventTypes: ['receive', 'spend'], fromTimestamp: '1', toTimestamp: '2' },
    });
  });

  it('should review only the plain events in the note when the report includes other types', async () => {
    const wrapper = mountNote([{ ...receive, eventType: 'spend' }]);
    await wrapper.setProps({
      filter: { asset: 'USD', eventTypes: ['spend', 'informational'], fromTimestamp: 1, toTimestamp: 2 },
    });

    expect(wrapper.findAllComponents(RouterLinkStub)[0].props('to')).toMatchObject({
      query: { asset: 'USD', eventSubtypes: 'none', eventTypes: ['spend'], fromTimestamp: '1', toTimestamp: '2' },
    });
  });

  it('should stay one line while the events barely move the total, until opened', async () => {
    const wrapper = mountNote([receive], BigNumber('10000000'));
    const toggle = wrapper.get('[data-testid="pnl-transfers-toggle"]');

    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(wrapper.find('[data-testid="pnl-transfers-details"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-transfers-receives"]').text()).toContain('361299');

    await toggle.trigger('click');
    expect(wrapper.find('[data-testid="pnl-transfers-details"]').exists()).toBe(true);
  });

  it('should open by itself when the events make up a large part of the total, and stay closed once dismissed', async () => {
    const wrapper = mountNote([receive], BigNumber('-400000'));
    expect(wrapper.find('[data-testid="pnl-transfers-details"]').exists()).toBe(true);

    await wrapper.get('[data-testid="pnl-transfers-toggle"]').trigger('click');
    await wrapper.setProps({ totalPnl: BigNumber('-390000') });
    expect(wrapper.find('[data-testid="pnl-transfers-details"]').exists()).toBe(false);

    await wrapper.setProps({ filter: { fromTimestamp: 3, toTimestamp: 4 } });
    expect(wrapper.find('[data-testid="pnl-transfers-details"]').exists()).toBe(true);
  });

  it.each([
    ['untaxed', { taxable: false }],
    ['typed', { eventSubtype: 'reward' }],
    ['protocol-specific', { counterparty: 'weth', scope: PnlRuleScope.PROTOCOL }],
    ['unmatched', { matchedEvents: 0 }],
  ])('should stay away for %s events', (_, overrides) => {
    const wrapper = mountNote([{ ...receive, ...overrides }]);
    expect(wrapper.find('[data-testid="pnl-transfers-note"]').exists()).toBe(false);
  });
});
