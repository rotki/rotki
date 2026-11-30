import type { PnlHealth } from '@/modules/history/pnl/types';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { mount, type VueWrapper } from '@vue/test-utils';
import { assert, describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiButton',
  props: {
    loading: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :data-loading="String(loading)"><slot /></button>',
});

const RouterLinkStub = defineComponent({
  inheritAttrs: false,
  name: 'RouterLink',
  props: {
    to: { required: true, type: [String, Object] },
  },
  template: '<a v-bind="$attrs"><slot /></a>',
});

function makeHealth(overrides: Partial<PnlHealth> = {}): PnlHealth {
  return {
    openDataIssues: { byKind: {}, total: 0 },
    stale: false,
    unprocessedFromTs: null,
    ...overrides,
  };
}

describe('pnl health alerts', () => {
  function mountAlerts(props: {
    fromTimestamp?: number;
    health: PnlHealth;
    numUnpricedEvents: number;
    processingFailure?: string;
    processingState?: ProcessingState;
    toTimestamp?: number;
  }): VueWrapper {
    return mount(PnlHealthAlerts, {
      global: {
        stubs: {
          RouterLink: RouterLinkStub,
          RuiAlert: RuiAlertStub,
          RuiButton: RuiButtonStub,
        },
      },
      props: {
        processingState: ProcessingState.IDLE,
        ...props,
      },
    });
  }

  it('should render nothing when cost basis is fresh and inputs are complete', () => {
    const wrapper = mountAlerts({
      health: makeHealth(),
      numUnpricedEvents: 0,
    });

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
  });

  it('should show stale warning with Process now action and processing error states', async () => {
    const wrapper = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs: 1700000000000 }),
      numUnpricedEvents: 2,
      processingFailure: 'Worker crashed',
      processingState: ProcessingState.FAILED,
    });

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-process-failed"]').text()).toContain('history.pnl.health.process_failed');
    expect(wrapper.get('[data-testid="pnl-process-failed"]').text()).toContain('Worker crashed');

    await wrapper.get('[data-testid="pnl-process-now"]').trigger('click');
    expect(wrapper.emitted('process-now')).toHaveLength(1);
  });

  it('should show unpriced events and open data issues links with exact routes when not stale', () => {
    const wrapper = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: {
          byKind: { negative_balance: 1, unmatched_bridge: 2 },
          total: 3,
        },
      }),
      numUnpricedEvents: 4,
      toTimestamp: 1767225599,
    });

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-unpriced-row"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-data-issues-row"]').exists()).toBe(true);

    const links = wrapper.findAllComponents(RouterLinkStub);
    const unpricedLink = links.find(link => link.attributes('data-testid') === 'pnl-unpriced-link');
    assert(unpricedLink);
    expect(unpricedLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    const issuesLink = links.find(link => link.attributes('data-testid') === 'pnl-data-issues-link');
    assert(issuesLink);
    expect(issuesLink.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
    });
  });
});
