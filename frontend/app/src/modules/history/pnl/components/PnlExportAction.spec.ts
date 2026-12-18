import { makePnlSummary, makePnlTotals } from '@test/fixtures/pnl-report';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import PnlExportAction from '@/modules/history/pnl/components/PnlExportAction.vue';

const filter = { fromTimestamp: 1735689600, toTimestamp: 1767225599 };
const stale = makePnlSummary({ health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 0 } });
const empty = makePnlSummary({
  exportCounts: { ...makePnlSummary().exportCounts, acquisitions_and_transfers: 0 },
  totals: makePnlTotals({ numEvents: 0 }),
});

function mountAction(props: Partial<InstanceType<typeof PnlExportAction>['$props']> = {}): VueWrapper {
  return mount(PnlExportAction, {
    global: {
      stubs: {
        PnlExportPanel: {
          props: ['blockedReason', 'fromTimestamp', 'periodLabel', 'toTimestamp'],
          template: '<button data-testid="panel" :data-blocked="blockedReason" :data-label="periodLabel" :data-from="fromTimestamp" :data-to="toTimestamp" @click="$emit(\'close\')" />',
        },
        RuiMenu: {
          emits: ['update:modelValue'],
          props: ['modelValue'],
          template: '<div><slot name="activator" :attrs="{ onClick: () => $emit(\'update:modelValue\', true) }" /><slot v-if="modelValue" /></div>',
        },
        RuiTooltip: {
          props: ['disabled'],
          template: '<div><slot name="activator" /><span v-if="!disabled" data-testid="reason"><slot /></span></div>',
        },
      },
    },
    props: { filter, summary: makePnlSummary(), ...props },
  });
}

describe('pnlExportAction', () => {
  it('should open the export beside the button and close it when the panel asks', async () => {
    const wrapper = mountAction();
    expect(wrapper.find('[data-testid="reason"]').exists()).toBe(false);

    await wrapper.get('[data-testid="pnl-export-button"]').trigger('click');
    await wrapper.get('[data-testid="panel"]').trigger('click');
    expect(wrapper.find('[data-testid="panel"]').exists()).toBe(false);
  });

  it.each([
    ['blocked_processing', { processing: true }],
    ['blocked_stale', { summary: stale }],
    ['blocked_empty', { summary: empty }],
  ])('should disable the button and say why: %s', (reason, props) => {
    const wrapper = mountAction(props);
    expect(wrapper.get('[data-testid="pnl-export-button"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="reason"]').text()).toBe(`history.pnl.export.${reason}`);
  });

  it('should keep the open panel on the loaded 2025 report and block it until the newly selected period loads', async () => {
    const wrapper = mountAction();
    await wrapper.get('[data-testid="pnl-export-button"]').trigger('click');
    const panel = (): ReturnType<VueWrapper['get']> => wrapper.get('[data-testid="panel"]');
    expect(panel().attributes('data-label')).toContain('2025');
    expect(panel().attributes()).toMatchObject({ 'data-from': '1735689600', 'data-to': '1767225599' });
    expect(panel().attributes('data-blocked')).toBeUndefined();

    await wrapper.setProps({ updating: true });
    expect(panel().attributes('data-label')).toContain('2025');
    expect(panel().attributes('data-label')).not.toContain('2022');
    expect(panel().attributes('data-blocked')).toBe('history.pnl.updating');

    await wrapper.setProps({ filter: { fromTimestamp: 1640995200, toTimestamp: 1672531199 }, updating: false });
    expect(panel().attributes('data-label')).toContain('2022');
    expect(panel().attributes()).toMatchObject({ 'data-from': '1640995200', 'data-to': '1672531199' });
    expect(panel().attributes('data-blocked')).toBeUndefined();
  });

  it('should stay disabled while there is no report or it is being replaced', () => {
    for (const props of [{ summary: undefined }, { updating: true }])
      expect(mountAction(props).get('[data-testid="pnl-export-button"]').attributes('disabled')).toBeDefined();
  });
});
