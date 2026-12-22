import type { PnlUnruledEventGroup } from '@/modules/history/pnl/types';
import type { useAccountingApi } from '@/modules/settings/api/use-accounting-api';
import { makePnlUnruledEvent, makePnlUnruledEventGroup } from '@test/fixtures/pnl-report';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import PnlUnruledEvents from '@/modules/history/pnl/components/PnlUnruledEvents.vue';

const { addAccountingRule } = vi.hoisted(() => ({
  addAccountingRule: vi.fn<ReturnType<typeof useAccountingApi>['addAccountingRule']>(),
}));

vi.mock('@/modules/settings/api/use-accounting-api', () => ({
  useAccountingApi: (): Pick<ReturnType<typeof useAccountingApi>, 'addAccountingRule'> => ({ addAccountingRule }),
}));

const EventsDialog = defineComponent({
  emits: ['close'],
  name: 'AccountingRuleEventsDialog',
  props: ['eventIds', 'title'],
  template: '<button data-testid="close-events" @click="$emit(\'close\')">{{ eventIds.join() }}</button>',
});

const stubs = {
  AccountingRuleEventCell: {
    props: ['eventType', 'eventSubtype'],
    template: '<span>{{ eventType }}/{{ eventSubtype }}</span>',
  },
  AccountingRuleEventsDialog: EventsDialog,
  AccountingRuleWithLinkedSetting: {
    emits: ['update:modelValue'],
    props: ['identifier', 'modelValue'],
    template: '<button :data-testid="identifier" @click="$emit(\'update:modelValue\', { value: true })" />',
  },
  AssetAmountDisplay: {
    props: ['amount', 'asset', 'decimals'],
    template: '<span>{{ amount.toFixed(decimals ?? 2) }} {{ asset }}</span>',
  },
  BigDialog: {
    emits: ['confirm', 'cancel'],
    props: ['action', 'display', 'failure'],
    template: `
      <div v-if="display">
        <slot name="subtitle" />
        <span v-if="failure" data-testid="save-failure">{{ failure.message }}</span>
        <slot />
        <button data-testid="confirm" :disabled="action.disabled" @click="$emit('confirm')" />
        <button data-testid="cancel" @click="$emit('cancel')" />
      </div>
    `,
  },
  CounterpartyDisplay: { props: ['counterparty'], template: '<span>{{ counterparty }}</span>' },
  CounterpartyInput: {
    emits: ['update:modelValue'],
    props: ['disabled', 'modelValue'],
    template: `
      <button data-testid="counterparty" :disabled="disabled" @click="$emit('update:modelValue', '')">{{ modelValue }}</button>
    `,
  },
  CopyTooltip: { template: '<span><slot /></span>' },
  ExternalLink: true,
  HistoryEventTypeForm: {
    emits: ['update:eventSubtype'],
    props: ['disabled', 'eventType', 'eventSubtype'],
    template: `
      <button data-testid="match" :disabled="disabled" @click="$emit('update:eventSubtype', 'interest')">
        {{ eventType }}/{{ eventSubtype }}
      </button>
    `,
  },
  LocationIcon: { props: ['item'], template: '<span>{{ item }}</span>' },
};

function unruledGroups(): PnlUnruledEventGroup[] {
  return [
    makePnlUnruledEventGroup({
      counterparty: 'aave',
      events: [
        makePnlUnruledEvent({ eventIdentifier: 2 }),
        makePnlUnruledEvent({ asset: 'BTC', eventIdentifier: 3, location: 'base' }),
      ],
    }),
    makePnlUnruledEventGroup({
      events: [makePnlUnruledEvent({ eventIdentifier: 1 })],
    }),
    makePnlUnruledEventGroup({
      counterparty: 'aave',
      events: [makePnlUnruledEvent({ eventIdentifier: 4 })],
      eventType: 'spend',
    }),
    makePnlUnruledEventGroup({
      counterparty: 'aave',
      events: [makePnlUnruledEvent({ eventIdentifier: 5 })],
      eventSubtype: 'fee',
    }),
  ];
}

function mountReview(
  rows: PnlUnruledEventGroup[] = unruledGroups(),
  totalCount?: number,
): VueWrapper<InstanceType<typeof PnlUnruledEvents>> {
  return mount(PnlUnruledEvents, {
    global: { provide: libraryDefaults, stubs },
    props: { groups: rows, totalCount },
  });
}

async function openGeneralRule(): Promise<VueWrapper<InstanceType<typeof PnlUnruledEvents>>> {
  const wrapper = mountReview();
  await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
  await wrapper.get('[data-testid="pnl-unruled-general"]').trigger('click');
  return wrapper;
}

describe('pnlUnruledEvents', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    addAccountingRule.mockReset().mockResolvedValue(true);
  });

  it('should focus the review from the rules section only when the report is ready', async () => {
    const wrapper = mount(PnlUnruledEvents, {
      attachTo: document.body,
      global: { provide: libraryDefaults, stubs },
      props: { disabled: true, groups: unruledGroups() },
    });
    const toggle = wrapper.get('[data-testid="pnl-unruled-toggle"]');
    const scroll = vi.spyOn(toggle.element, 'scrollIntoView').mockImplementation(() => {});
    wrapper.vm.review();
    await nextTick();
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(scroll).not.toHaveBeenCalled();

    await wrapper.setProps({ disabled: false });
    wrapper.vm.review();
    await nextTick();
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(toggle.element);
    expect(scroll).toHaveBeenCalledWith({ block: 'center' });
  });

  it.each([
    ['pnl-unruled-inspect', 'close-events'],
    ['pnl-unruled-general', 'cancel'],
    ['pnl-unruled-specific', 'cancel'],
  ])('should return focus to %s after the dialog closes', async (openerId, closeId) => {
    const wrapper = mount(PnlUnruledEvents, {
      attachTo: document.body,
      global: { provide: libraryDefaults, stubs },
      props: { groups: unruledGroups() },
    });
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    const opener = wrapper.get<HTMLButtonElement>(`[data-testid="${openerId}"]`);
    opener.element.focus();
    await opener.trigger('click');
    const close = wrapper.get<HTMLButtonElement>(`[data-testid="${closeId}"]`);
    close.element.focus();
    expect(document.activeElement).toBe(close.element);
    await close.trigger('click');
    await nextTick();
    expect(document.activeElement).toBe(opener.element);
  });

  it('should put the largest exact type, subtype and counterparty group first and reveal each event on demand', async () => {
    const wrapper = mountReview();
    const toggle = wrapper.get('[data-testid="pnl-unruled-toggle"]');
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(wrapper.text()).toMatch(/5.*history\.pnl\.health\.unruled_events/);
    expect(wrapper.find('[data-testid="pnl-unruled-review"]').exists()).toBe(false);
    await toggle.trigger('click');

    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(wrapper.text()).toContain('history.pnl.unruled.treatment');
    const groups = wrapper.findAll('[data-testid="pnl-unruled-group"]');
    expect(groups).toHaveLength(4);
    expect(groups[0].text()).toContain('receive/reward');
    expect(groups[0].text()).toContain('aave');
    expect(groups[0].text()).toContain('history.pnl.unruled.count::2');
    expect(groups[1].text()).toContain('history.pnl.unruled.no_counterparty');
    expect(groups[0].findAll('[data-testid="pnl-unruled-event"]')).toHaveLength(1);
    expect(groups[0].text()).toContain('history.pnl.rules.event_id_single::2');
    expect(groups[0].text()).toContain('May 17, 2022 00:00:00 · UTC');
    expect(groups[0].text()).toContain('ethereum');
    expect(groups[0].text()).toContain('0.775 ETH');

    await groups[0].get('[data-testid="pnl-unruled-more-events"]').trigger('click');
    const revealed = groups[0].findAll('[data-testid="pnl-unruled-event"]');
    expect(revealed).toHaveLength(2);
    expect(revealed[1].text()).toContain('0.775 BTC');
    expect(revealed[1].text()).toContain('base');
    await revealed[1].get('[data-testid="pnl-unruled-inspect"]').trigger('click');
    expect(wrapper.getComponent(EventsDialog).props('eventIds')).toEqual([3]);
    expect(wrapper.getComponent(EventsDialog).props('title')).toBe('history.pnl.unruled.event_details');
    await wrapper.get('[data-testid="close-events"]').trigger('click');
    expect(wrapper.findComponent(EventsDialog).exists()).toBe(false);
    expect(groups[0].findAll('[data-testid="pnl-unruled-event"]')).toHaveLength(2);
    const updatedGroups = unruledGroups();
    updatedGroups[0] = {
      ...updatedGroups[0],
      count: 3,
      events: [makePnlUnruledEvent({ eventIdentifier: 16 }), ...updatedGroups[0].events],
    };
    await wrapper.setProps({ groups: updatedGroups });
    expect(wrapper.get('[data-testid="pnl-unruled-group"]').findAll('[data-testid="pnl-unruled-event"]')).toHaveLength(3);
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('false');
  });

  it.each(['general', 'specific'])('should require a deliberate treatment for each new %s airdrop rule', async (scope) => {
    const wrapper = mountReview([makePnlUnruledEventGroup({ counterparty: 'aave', eventSubtype: 'airdrop' })]);
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    const open = wrapper.get(`[data-testid="pnl-unruled-${scope}"]`);
    await open.trigger('click');
    const save = wrapper.get('[data-testid="confirm"]');
    expect(save.attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="pnl-unruled-confirm-untaxed"] input').setValue(true);
    expect(save.attributes('disabled')).toBeUndefined();
    await save.trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenCalledWith(expect.objectContaining({ taxable: { value: false } }));

    await open.trigger('click');
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenLastCalledWith(expect.objectContaining({ taxable: { value: true } }));
  });

  it('should require a new confirmation when broadening a non-taxable rule to all counterparties', async () => {
    const wrapper = await openGeneralRule();
    const save = wrapper.get('[data-testid="confirm"]');
    await wrapper.get('[data-testid="pnl-unruled-confirm-untaxed"] input').setValue(true);
    expect(save.attributes('disabled')).toBeUndefined();
    await wrapper.get('[data-testid="counterparty"]').trigger('click');
    expect(save.attributes('disabled')).toBeDefined();
  });

  it('should include every matching counterparty in a default rule preview even when the source event has none', async () => {
    const wrapper = mountReview();
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    await wrapper.findAll('[data-testid="pnl-unruled-general"]')[1].trigger('click');
    expect(wrapper.get('[data-testid="counterparty"]').text()).toBe('');
    expect(wrapper.get('[data-testid="pnl-unruled-preview"]').text())
      .toBe('history.pnl.unruled.preview::3 history.pnl.unruled.scope_default');
    await wrapper.get('[data-testid="pnl-unruled-confirm-untaxed"] input').setValue(true);
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenCalledWith(expect.objectContaining({
      counterparty: null,
      eventSubtype: 'reward',
      eventType: 'receive',
    }));
    expect(wrapper.emitted('saved')).toEqual([[]]);
  });

  it('should include omitted counterparties only in the default rule preview', async () => {
    const wrapper = mountReview([makePnlUnruledEventGroup({
      counterparty: 'aave',
      count: 25,
      defaultRuleCount: 224,
    })], 230);
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    await wrapper.get('[data-testid="pnl-unruled-general"]').trigger('click');
    const preview = wrapper.get('[data-testid="pnl-unruled-preview"]');
    expect(preview.text()).toBe('history.pnl.unruled.preview::25 history.pnl.unruled.scope_protocol');
    await wrapper.get('[data-testid="counterparty"]').trigger('click');
    expect(preview.text()).toBe('history.pnl.unruled.preview::224 history.pnl.unruled.scope_default');
  });

  it('should preview the full report including groups beyond the visible page and include other counterparties only for a default rule', async () => {
    const wrapper = mountReview([
      ...unruledGroups(),
      makePnlUnruledEventGroup({ counterparty: 'compound', events: [makePnlUnruledEvent({ eventIdentifier: 6 })] }),
      makePnlUnruledEventGroup({ counterparty: 'balancer', events: [makePnlUnruledEvent({ eventIdentifier: 7 })] }),
    ]);
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-unruled-group"]')).toHaveLength(5);
    await wrapper.get('[data-testid="pnl-unruled-general"]').trigger('click');
    expect(wrapper.get('[data-testid="match"]').text()).toBe('receive/reward');
    const counterparty = wrapper.get('[data-testid="counterparty"]');
    expect(counterparty.text()).toBe('aave');
    const preview = wrapper.get('[data-testid="pnl-unruled-preview"]');
    expect(preview.text()).toBe('history.pnl.unruled.preview::2 history.pnl.unruled.scope_protocol');

    await counterparty.trigger('click');
    expect(preview.text()).toBe('history.pnl.unruled.preview::5 history.pnl.unruled.scope_default');
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeUndefined();
    await wrapper.get('[data-testid="match"]').trigger('click');
    expect(preview.text()).toBe('history.pnl.unruled.no_matches');
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="cancel"]').trigger('click');
    expect(addAccountingRule).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="pnl-unruled-more-groups"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-unruled-group"]')).toHaveLength(6);
    expect(wrapper.text()).toContain('balancer');
  });

  it('should submit the edited general rule without event IDs and signal reprocessing only after a successful retry', async () => {
    addAccountingRule.mockRejectedValueOnce(new Error('Rule already exists'));
    const wrapper = await openGeneralRule();
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="save-failure"]').text()).toBe('Rule already exists');
    expect(wrapper.emitted('saved')).toBeUndefined();
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenLastCalledWith({
      accountingTreatment: null,
      countCostBasisPnl: { value: false },
      countEntireAmountSpend: { value: false },
      counterparty: 'aave',
      eventSubtype: 'reward',
      eventType: 'receive',
      taxable: { value: true },
    });
    expect(wrapper.emitted('saved')).toEqual([[]]);
    expect(wrapper.find('[data-testid="pnl-unruled-preview"]').exists()).toBe(false);
  });

  it.each([true, false])('should keep a newer draft intact and refresh only on success when a closed editor finishes saving (%s)', async (success) => {
    let finish: (() => void) | undefined;
    addAccountingRule.mockReturnValueOnce(new Promise<boolean>((resolve, reject) => {
      finish = (): void => success ? resolve(true) : reject(new Error('Late failure'));
    }));
    const wrapper = await openGeneralRule();
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await wrapper.get('[data-testid="cancel"]').trigger('click');
    expect(wrapper.find('[data-testid="pnl-unruled-preview"]').exists()).toBe(false);
    expect(wrapper.emitted('saved')).toBeUndefined();

    await wrapper.get('[data-testid="pnl-unruled-specific"]').trigger('click');
    assert(finish);
    finish();
    await flushPromises();
    expect(wrapper.emitted('saved')).toEqual(success ? [[]] : undefined);
    expect(wrapper.get('[data-testid="pnl-unruled-preview"]').text()).toBe('history.pnl.unruled.only_event::2');
    expect(wrapper.find('[data-testid="save-failure"]').exists()).toBe(false);
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenLastCalledWith(expect.objectContaining({ eventIds: [2] }));
  });

  it('should use exact group and report totals when server-side caps truncate sample events or groups', async () => {
    const wrapper = mountReview([
      makePnlUnruledEventGroup({
        counterparty: 'aave',
        count: 25,
        events: [
          makePnlUnruledEvent({ eventIdentifier: 10 }),
          makePnlUnruledEvent({ eventIdentifier: 9 }),
        ],
      }),
    ], 50);

    expect(wrapper.text()).toMatch(/50.*history\.pnl\.health\.unruled_events/);
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    const group = wrapper.get('[data-testid="pnl-unruled-group"]');
    expect(group.text()).toContain('history.pnl.unruled.count::25');
    expect(group.find('[data-testid="pnl-unruled-group-truncated"]').exists()).toBe(false);

    await group.get('[data-testid="pnl-unruled-more-events"]').trigger('click');
    expect(group.findAll('[data-testid="pnl-unruled-event"]')).toHaveLength(2);
    expect(group.get('[data-testid="pnl-unruled-group-truncated"]').text())
      .toBe('history.pnl.unruled.latest_events::2, 25');

    await wrapper.get('[data-testid="pnl-unruled-general"]').trigger('click');
    expect(wrapper.get('[data-testid="pnl-unruled-preview"]').text())
      .toBe('history.pnl.unruled.preview::25 history.pnl.unruled.scope_protocol');
  });

  it('should lock a single-event override to the chosen event and refuse a stale selection during a report refresh', async () => {
    const rows = unruledGroups();
    const wrapper = mountReview(rows);
    await wrapper.get('[data-testid="pnl-unruled-toggle"]').trigger('click');
    const first = wrapper.get('[data-testid="pnl-unruled-group"]');
    await first.get('[data-testid="pnl-unruled-more-events"]').trigger('click');
    await first.findAll('[data-testid="pnl-unruled-specific"]')[1].trigger('click');
    expect(wrapper.get('[data-testid="pnl-unruled-preview"]').text()).toBe('history.pnl.unruled.only_event::3');
    expect(wrapper.get('[data-testid="match"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="counterparty"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="taxable"]').trigger('click');
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeUndefined();
    await wrapper.setProps({ disabled: true });
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="pnl-unruled-general"]').attributes('disabled')).toBeDefined();
    const withoutThird = rows.map(group => ({
      ...group,
      events: group.events.filter(event => event.eventIdentifier !== 3),
    }));
    await wrapper.setProps({ disabled: false, groups: withoutThird });
    expect(wrapper.get('[data-testid="pnl-unruled-preview"]').text()).toBe('history.pnl.unruled.event_changed');
    expect(wrapper.get('[data-testid="confirm"]').attributes('disabled')).toBeDefined();
    await wrapper.setProps({ groups: rows });
    await wrapper.get('[data-testid="confirm"]').trigger('click');
    await flushPromises();
    expect(addAccountingRule).toHaveBeenCalledWith(expect.objectContaining({
      counterparty: 'aave',
      eventIds: [3],
      eventSubtype: 'reward',
      eventType: 'receive',
    }));
    expect(wrapper.emitted('saved')).toEqual([[]]);
  });
});
