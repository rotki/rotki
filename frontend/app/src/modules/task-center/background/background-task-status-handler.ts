import type { StateHandler } from '@/modules/core/messaging/interfaces';
import { createStateHandler } from '@/modules/core/messaging/utils';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { BackgroundTaskKind, backgroundTaskKindOf, BackgroundTaskStatus, type BackgroundTaskStatusData } from './background-task-types';
import { useBackgroundTasks } from './use-background-tasks';

/**
 * Shows each backend task manager task as a dock row while it runs and mirrors historical
 * balance processing lifecycle transitions into the shared processing store. Detection and
 * remediation share the same task kind but do not determine the outcome of a processing pass.
 */
export function createBackgroundTaskStatusHandler(): StateHandler<BackgroundTaskStatusData> {
  const { onStatus } = useBackgroundTasks();
  const processingStore = useHistoricalBalanceProcessingStore();
  return createStateHandler<BackgroundTaskStatusData>((data) => {
    onStatus(data);
    if (backgroundTaskKindOf(data.kind) !== BackgroundTaskKind.HISTORICAL_BALANCES || data.subject.operation !== 'processing')
      return;

    switch (data.status) {
      case BackgroundTaskStatus.STARTED:
        processingStore.notifyHistoricalBalanceProcessingStarted();
        break;
      case BackgroundTaskStatus.FAILED:
        processingStore.notifyHistoricalBalanceProcessingFailed(data.error);
        break;
      case BackgroundTaskStatus.CANCELLED:
      case BackgroundTaskStatus.FINISHED:
        processingStore.notifyHistoricalBalanceProcessingStopped();
        break;
    }
  });
}
