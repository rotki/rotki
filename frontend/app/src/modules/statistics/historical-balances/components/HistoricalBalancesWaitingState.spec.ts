import type { HistoricalBalanceProcessingProgress } from '@/modules/history/balances/use-historical-balance-processing-store';
import { RuiProgress } from '@rotki/ui-library';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import HistoricalBalancesWaitingState from '@/modules/statistics/historical-balances/components/HistoricalBalancesWaitingState.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';
import { createRuiPlugin } from '@/plugins/rui';

interface WaitingStateProps {
  failure?: string;
  phase?: HistoricalBalanceProcessingPhase;
  processing?: boolean;
  processingState?: ProcessingState;
  progress?: HistoricalBalanceProcessingProgress;
  syncing?: boolean;
}

function createWrapper(props: WaitingStateProps = {}): VueWrapper<InstanceType<typeof HistoricalBalancesWaitingState>> {
  return mount(HistoricalBalancesWaitingState, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        NoDataScreen: {
          template: '<div><slot name="title" /><slot /></div>',
        },
      },
    },
    props: {
      failure: props.failure,
      phase: props.phase,
      processing: props.processing ?? false,
      processingState: props.processingState ?? ProcessingState.IDLE,
      progress: props.progress,
      syncing: props.syncing ?? false,
    },
  });
}

describe('historical balances waiting state', () => {
  it('should show the waiting message and emit process when the action is clicked', async () => {
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=historical-balances-waiting]').text()).toContain('historical_balances.processing.waiting_title');
    expect(wrapper.text()).toContain('historical_balances.processing.waiting_message');
    expect(wrapper.text()).not.toContain('historical_balances.empty');
    expect(wrapper.find('[data-testid=historical-balances-waiting-progress]').exists()).toBe(false);

    await wrapper.get('[data-testid=historical-balances-process]').trigger('click');

    expect(wrapper.emitted('process')).toHaveLength(1);
  });

  it('should show indeterminate progress and hide the action while processing without counts', () => {
    const wrapper = createWrapper({ processing: true, processingState: ProcessingState.RUNNING });

    expect(wrapper.text()).toContain('historical_balances.processing.running_message');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-waiting-progress]').exists()).toBe(true);
    expect(wrapper.getComponent(RuiProgress).props('variant')).toBe('indeterminate');
  });

  it('should show the active phase label while processing', () => {
    const balances = createWrapper({
      phase: HistoricalBalanceProcessingPhase.BALANCES,
      processing: true,
      processingState: ProcessingState.RUNNING,
    });
    expect(balances.text()).toContain('historical_balances.processing.phase_balances');

    const costBasis = createWrapper({
      phase: HistoricalBalanceProcessingPhase.COST_BASIS,
      processing: true,
      processingState: ProcessingState.RUNNING,
    });
    expect(costBasis.text()).toContain('historical_balances.processing.phase_cost_basis');
  });

  it('should show determinate progress and counts while processing reports progress', () => {
    const wrapper = createWrapper({
      processing: true,
      processingState: ProcessingState.RUNNING,
      progress: { current: 25, total: 100 },
    });

    const progress = wrapper.getComponent(RuiProgress);
    expect(progress.props('variant')).toBe('determinate');
    expect(progress.props('value')).toBe(25);
    expect(wrapper.get('[data-testid=historical-balances-waiting-progress]').text()).toContain('historical_balances.processing.progress');
  });

  it('should explain when processing could not start', () => {
    const wrapper = createWrapper({ processingState: ProcessingState.NOT_STARTED });

    expect(wrapper.get('[data-testid=historical-balances-process-not-started]').text()).toContain('historical_balances.processing.not_started');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should display the failure reason when starting processing fails', () => {
    const wrapper = createWrapper({ failure: 'backend down', processingState: ProcessingState.FAILED });

    expect(wrapper.get('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.failed');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should display a run failure message with or without backend details', () => {
    const withDetails = createWrapper({ failure: 'database is locked', processingState: ProcessingState.RUN_FAILED });
    expect(withDetails.get('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.run_failed');
    expect(withDetails.find('[data-testid=historical-balances-process]').exists()).toBe(true);

    const generic = createWrapper({ processingState: ProcessingState.RUN_FAILED });
    expect(generic.get('[data-testid=historical-balances-process-failed]').text()).toContain('historical_balances.processing.run_failed_generic');
    expect(generic.find('[data-testid=historical-balances-process]').exists()).toBe(true);
  });

  it('should hide stale not-started and failure messages while processing is active', () => {
    const notStarted = createWrapper({ processing: true, processingState: ProcessingState.NOT_STARTED });
    expect(notStarted.find('[data-testid=historical-balances-process-not-started]').exists()).toBe(false);

    const failed = createWrapper({ failure: 'backend down', processing: true, processingState: ProcessingState.FAILED });
    expect(failed.find('[data-testid=historical-balances-process-failed]').exists()).toBe(false);

    const runFailed = createWrapper({ failure: 'db locked', processing: true, processingState: ProcessingState.RUN_FAILED });
    expect(runFailed.find('[data-testid=historical-balances-process-failed]').exists()).toBe(false);
  });

  it('should show indeterminate syncing progress and hide the action and stale errors while history is syncing', () => {
    const wrapper = createWrapper({
      failure: 'backend down',
      processing: false,
      processingState: ProcessingState.FAILED,
      progress: { current: 50, total: 100 },
      syncing: true,
    });

    expect(wrapper.text()).toContain('historical_balances.processing.syncing');
    expect(wrapper.find('[data-testid=historical-balances-process]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=historical-balances-process-failed]').exists()).toBe(false);
    expect(wrapper.getComponent(RuiProgress).props('variant')).toBe('indeterminate');
  });
});
