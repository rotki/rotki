import type { PendingTask } from '@/modules/core/tasks/types';
import type { ActivityId, ActivityKind } from '@/modules/task-center/core/types';
import { ok, type Result } from 'plainfp/result';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { useHistoricalBalancesApi } from '@/modules/balances/api/use-historical-balances-api';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { onActionableError, type TaskError } from '@/modules/core/tasks/task-result';
import {
  costBasisReprocessingActivity,
  historicalBalancesActivity,
} from '@/modules/history/balances/historical-balances.activity';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { activityLabelFor } from '@/modules/task-center/activity-labels';
import { type NativeActivitySpec, useNativeTask } from '@/modules/task-center/use-native-task';

interface ProcessingTaskOptions {
  readonly id: ActivityId;
  readonly kind: ActivityKind;
  readonly rerunnable: boolean;
  readonly startTask: () => Promise<PendingTask>;
  readonly subtitleKey: MessageKey;
}

interface ProcessingTrigger {
  completedBefore: number;
  started: boolean;
}

interface UseHistoricalBalancesReturn {
  /**
   * @returns whether processing started or was already running, so a completion message will
   * follow; false when the backend could not start it, such as while a profit and loss report is
   * gathering history
   */
  triggerHistoricalBalancesProcessing: () => Promise<boolean>;
  /**
   * Wipes materialized cost basis and triggers reprocessing.
   *
   * @returns whether a pass started or was already running (in which case cost basis is still
   * wiped so the scheduler picks it up next), so a completion message will follow; false when
   * history fetching is running or the feature is disabled
   */
  triggerCostBasisReprocessing: () => Promise<boolean>;
}

/**
 * Triggers backend historical-balance processing as one HISTORICAL_BALANCES activity.
 *
 * @remarks
 * The orchestrator owns its liveness, progress, cancellation and re-run, which is what lets the
 * smart re-run policy fire when an event edit invalidates historical balances. This fires the
 * single backend task and awaits it; the backend streams fine-grained progress over the websocket,
 * which the progress handler pushes onto the activity through `orchestrator.reportProgress` rather
 * than into a parallel status store.
 */
export function useHistoricalBalances(): UseHistoricalBalancesReturn {
  const { t } = useI18n({ useScope: 'global' });

  const { processHistoricalBalances, reprocessCostBasis } = useHistoricalBalancesApi();
  const processing = useHistoricalBalanceProcessingStore();
  const { submitTask } = useNativeTask();

  /**
   * The WebSocket completion can arrive before the previous trigger's task result is polled.
   * A caller editing history after that completion needs a fresh pass, even if the orchestrator
   * still shares the previous trigger's promise. Concurrent callers share the follow-up as well.
   */
  async function runProcessingTask({
    id,
    kind,
    rerunnable,
    startTask,
    subtitleKey,
  }: ProcessingTaskOptions): Promise<boolean> {
    if (!import.meta.env.VITE_ACCOUNTING_UPDATE) {
      return false;
    }

    const sameSession = captureSession();
    const completedAtRequest = processing.historicalBalanceProcessingCompleted;
    const activity: NativeActivitySpec<ProcessingTrigger> = {
      id,
      kind,
      rerunnable,
      run: async ({ runTask }): Promise<Result<ProcessingTrigger, TaskError>> => {
        const completedBefore = processing.historicalBalanceProcessingCompleted;
        const result = await runTask<boolean>(startTask);
        return result.ok ? ok({ completedBefore, started: result.value }) : result;
      },
      subtitle: activityLabelFor(subtitleKey),
      title: t('task_center.group.historical_balances'),
    };

    let outcome = await submitTask(activity);
    if (outcome.ok && outcome.value.started && outcome.value.completedBefore < completedAtRequest && sameSession())
      outcome = await submitTask(activity);

    if (!sameSession())
      return false;

    onActionableError(outcome, (error) => {
      throw new Error(error.message);
    });
    return outcome.ok && outcome.value.started;
  }

  async function triggerHistoricalBalancesProcessing(): Promise<boolean> {
    return runProcessingTask({
      id: historicalBalancesActivity.id(),
      kind: historicalBalancesActivity.kind,
      rerunnable: true,
      startTask: processHistoricalBalances,
      subtitleKey: msg.$t('task_center.activity.historical_balances.processing'),
    });
  }

  async function triggerCostBasisReprocessing(): Promise<boolean> {
    return runProcessingTask({
      id: costBasisReprocessingActivity.id(),
      kind: costBasisReprocessingActivity.kind,
      rerunnable: false,
      startTask: reprocessCostBasis,
      subtitleKey: msg.$t('task_center.activity.historical_balances.cost_basis'),
    });
  }

  return {
    triggerCostBasisReprocessing,
    triggerHistoricalBalancesProcessing,
  };
}
