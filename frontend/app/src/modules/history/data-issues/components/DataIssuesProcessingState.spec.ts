import type { DataIssuesProcessingSnapshot } from '@/modules/history/data-issues/use-data-issues-health';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import DataIssuesProcessingState from '@/modules/history/data-issues/components/DataIssuesProcessingState.vue';
import { createRuiPlugin } from '@/plugins/rui';

function makeStatus(overrides: Partial<DataIssuesProcessingSnapshot> = {}): DataIssuesProcessingSnapshot {
  return {
    active: false,
    failed: false,
    hasCompletedFirstPass: false,
    notStarted: false,
    pendingDecodingCount: 0,
    ...overrides,
  };
}

function createWrapper(
  statusOverrides: Partial<DataIssuesProcessingSnapshot> = {},
  variant: 'banner' | 'panel' | 'screen' = 'screen',
): VueWrapper<InstanceType<typeof DataIssuesProcessingState>> {
  return mount(DataIssuesProcessingState, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        NoDataScreen: {
          template: '<div data-testid="no-data-screen-stub"><slot name="title" /><slot /></div>',
        },
      },
    },
    props: {
      status: makeStatus(statusOverrides),
      variant,
    },
  });
}

describe('dataIssuesProcessingState', () => {
  it('should show waiting title and process-now action before the first pass on screen variant', async () => {
    const wrapper = createWrapper({ active: false, hasCompletedFirstPass: false }, 'screen');

    expect(wrapper.text()).toContain('data_issues.empty.waiting_processing_title');
    expect(wrapper.text()).toContain('data_issues.processing.unprocessed_subtitle');
    expect(wrapper.find('[data-testid=data-issues-processing-progress]').exists()).toBe(false);

    await wrapper.get('[data-testid=data-issues-process-now]').trigger('click');
    expect(wrapper.emitted('process')).toHaveLength(1);
  });

  it('should show determinate progress and phase while active and hide the action button', () => {
    const wrapper = createWrapper({
      active: true,
      phase: HistoricalBalanceProcessingPhase.COST_BASIS,
      progress: { current: 25, total: 100 },
    }, 'screen');

    expect(wrapper.text()).toContain('data_issues.processing.phase_cost_basis');
    expect(wrapper.find('[data-testid=data-issues-processing-progress]').text()).toContain('data_issues.processing.progress');
    expect(wrapper.find('[data-testid=data-issues-process-now]').exists()).toBe(false);
  });

  it('should explain why cost basis is paused while waiting for prices', () => {
    const wrapper = createWrapper({ costBasisStalledReason: 'rate_limited', hasCompletedFirstPass: true });
    expect(wrapper.text()).toContain('task_center.cost_basis_stalled.rate_limited');
  });

  it('should explain how to update the report when only cost basis needs processing', async () => {
    const wrapper = createWrapper({ costBasisPending: true, hasCompletedFirstPass: true }, 'banner');
    expect(wrapper.text()).toContain('data_issues.processing.cost_basis_pending');
    await wrapper.get('[data-testid=data-issues-process-now]').trigger('click');
    expect(wrapper.emitted('process')).toHaveLength(1);
  });

  it('should show pending decoding copy when transactions await decoding', () => {
    const wrapper = createWrapper({
      active: false,
      hasCompletedFirstPass: true,
      pendingDecodingCount: 41,
    }, 'screen');

    expect(wrapper.text()).toContain('data_issues.processing.pending_decoding');
  });

  it('should show failure message and keep the retry action when a pass failed', async () => {
    const wrapper = createWrapper({
      active: false,
      failed: true,
      failure: 'database is locked',
      hasCompletedFirstPass: false,
    }, 'screen');

    const failureAlert = wrapper.get('[data-testid=data-issues-process-failed]');
    expect(failureAlert.text()).toContain('data_issues.processing.failed');

    await wrapper.get('[data-testid=data-issues-process-now]').trigger('click');
    expect(wrapper.emitted('process')).toHaveLength(1);
  });

  it('should show generic failure message when failed without details', () => {
    const wrapper = createWrapper({ active: false, failed: true }, 'panel');

    expect(wrapper.get('[data-testid=data-issues-panel-process-failed]').text()).toContain('data_issues.processing.failed_generic');
  });

  it('should show not-started notice when the backend declined to start processing', () => {
    const wrapper = createWrapper({ active: false, notStarted: true }, 'screen');

    expect(wrapper.get('[data-testid=data-issues-process-not-started]').text()).toContain('data_issues.processing.not_started');
  });

  it('should render panel waiting state with progress when active and process action when idle', async () => {
    const wrapper = createWrapper({ active: false, hasCompletedFirstPass: false }, 'panel');

    expect(wrapper.find('[data-testid=data-issues-panel-waiting-processing]').exists()).toBe(true);
    await wrapper.get('[data-testid=data-issues-panel-process-now]').trigger('click');
    expect(wrapper.emitted('process')).toHaveLength(1);

    await wrapper.setProps({ status: makeStatus({ active: true }) });
    expect(wrapper.find('[data-testid=data-issues-panel-processing-progress]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=data-issues-panel-process-now]').exists()).toBe(false);
  });

  it('should render an inline banner for later refreshes while keeping existing issues visible', async () => {
    const wrapper = createWrapper({ active: false, hasCompletedFirstPass: true }, 'banner');

    const banner = wrapper.get('[data-testid=data-issues-processing-banner]');
    expect(banner.text()).toContain('data_issues.empty.waiting_processing_title');
    expect(banner.text()).toContain('data_issues.processing.stale_subtitle');

    await banner.get('[data-testid=data-issues-process-now]').trigger('click');
    expect(wrapper.emitted('process')).toHaveLength(1);
  });
});
