import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, shallowRef, watch } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';

export const ProcessingState = {
  IDLE: 'idle',
  /** Started from the page or running in the background; waiting for the backend to report it finished. */
  RUNNING: 'running',
  /** The backend could not start it, because a profit and loss report is gathering history. */
  NOT_STARTED: 'not-started',
  /** Starting it failed; `failure` holds why. */
  FAILED: 'failed',
  /** The background processing pass itself failed; `failure` holds the backend error, if provided. */
  RUN_FAILED: 'run-failed',
  /** A run finished cleanly while the page was open, so an empty day is really empty. */
  DONE: 'done',
} as const;

export type ProcessingState = typeof ProcessingState[keyof typeof ProcessingState];

interface UseHistoricalBalancesProcessingReturn {
  state: ComputedRef<ProcessingState>;
  failure: ComputedRef<string | undefined>;
  processNow: () => Promise<void>;
  reprocessCostBasis: () => Promise<void>;
}

/**
 * The historical balances page's "Process now" action and what became of it.
 *
 * @remarks
 * The trigger returns once processing is scheduled, long before it is done, so a started run stays
 * running until the completion or failure message. Any completion counts, including a run the page
 * did not start, since after it every day's balances are current. When a background pass fails, the
 * backend emits completion from its `finally` block before reporting the failed task status, so the
 * failure state overrides `DONE` and surfaces the store's error.
 */
export function useHistoricalBalancesProcessing(): UseHistoricalBalancesProcessingReturn {
  const localState = shallowRef<ProcessingState>(ProcessingState.IDLE);
  const localFailure = shallowRef<string>();

  const {
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
    processingError,
    processingFailed,
    processingRunning,
  } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { triggerCostBasisReprocessing, triggerHistoricalBalancesProcessing } = useHistoricalBalances();

  const state = computed<ProcessingState>(() => {
    const local = get(localState);
    if (local === ProcessingState.RUNNING || get(processingRunning))
      return ProcessingState.RUNNING;
    if (local === ProcessingState.NOT_STARTED || local === ProcessingState.FAILED)
      return local;
    if (get(processingFailed))
      return ProcessingState.RUN_FAILED;
    return local;
  });

  const failure = computed<string | undefined>(() => {
    const current = get(state);
    if (current === ProcessingState.FAILED)
      return get(localFailure);
    if (current === ProcessingState.RUN_FAILED)
      return get(processingError);
    return undefined;
  });

  async function runTrigger(trigger: () => Promise<boolean>): Promise<void> {
    set(localFailure, undefined);
    set(localState, ProcessingState.RUNNING);
    try {
      if (!await trigger() && !get(processingRunning))
        set(localState, ProcessingState.NOT_STARTED);
    }
    catch (error: unknown) {
      set(localFailure, error instanceof Error ? error.message : String(error));
      set(localState, ProcessingState.FAILED);
    }
  }

  async function processNow(): Promise<void> {
    await runTrigger(triggerHistoricalBalancesProcessing);
  }

  async function reprocessCostBasis(): Promise<void> {
    await runTrigger(triggerCostBasisReprocessing);
  }

  watch(historicalBalanceProcessingCompleted, () => {
    set(localFailure, undefined);
    set(localState, ProcessingState.DONE);
  });

  watch(historicalBalanceProcessingFailed, () => {
    set(localFailure, undefined);
    set(localState, ProcessingState.IDLE);
  });

  watch(processingRunning, (running) => {
    if (running) {
      set(localFailure, undefined);
      if (get(localState) !== ProcessingState.RUNNING)
        set(localState, ProcessingState.IDLE);
    }
    else if (get(localState) === ProcessingState.RUNNING) {
      set(localState, ProcessingState.IDLE);
    }
  });

  return {
    failure,
    processNow,
    reprocessCostBasis,
    state,
  };
}
