import type { PremiumBackupFailure } from '@/modules/session/types';
import { backoff } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { useFailureMessage } from '@/modules/core/api/use-failure-message';
import { useNotifications } from '@/modules/core/notifications/use-notifications';
import { sessionWorkSignal } from '@/modules/core/session/session-lifecycle';
import { useSessionApi } from '@/modules/session/api/use-session-api';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useBackgroundTasks } from '@/modules/task-center/background/use-background-tasks';

/** Whether two reports describe the same failure streak, so polling sets nothing when none changed. */
function isSameBackupFailure(current?: PremiumBackupFailure, next?: PremiumBackupFailure): boolean {
  return current?.since === next?.since && current?.reason === next?.reason;
}

interface UsePeriodicDataFetcherReturn {
  check: () => Promise<void>;
}

export function usePeriodicDataFetcher(): UsePeriodicDataFetcherReturn {
  const periodicRunning = shallowRef<boolean>(false);

  const { t } = useI18n({ useScope: 'global' });

  const store = useSessionMetadataStore();
  const {
    backupFailure,
    connectedNodes,
    coolingDownNodes,
    failedToConnect,
    lastBalanceSave,
    lastDataUpload,
  } = storeToRefs(store);

  const { notifyFailure } = useNotifications();
  const { fetchPeriodicData } = useSessionApi();
  const { resync, syncCostBasisStalled } = useBackgroundTasks();
  const failureMessage = useFailureMessage();

  const check = async (): Promise<void> => {
    if (get(periodicRunning))
      return;

    set(periodicRunning, true);
    try {
      const requestedAt = Date.now();
      const result = await backoff(3, async () => fetchPeriodicData(), 10000, sessionWorkSignal());
      if (Object.keys(result).length === 0) {
        // an empty object means user is not logged in yet
        return;
      }

      const {
        connectedNodes: connected,
        coolingDownNodes: cooling,
        costBasisStalled,
        failedToConnect: failed,
        lastBalanceSave: balance,
        lastDataUploadTs: upload,
        premiumBackupFailure,
        runningTasks,
      } = result;

      resync(runningTasks, requestedAt);
      syncCostBasisStalled(costBasisStalled);

      if (get(lastBalanceSave) !== balance)
        set(lastBalanceSave, balance);

      if (get(lastDataUpload) !== upload)
        set(lastDataUpload, upload);

      if (!isSameBackupFailure(get(backupFailure), premiumBackupFailure))
        set(backupFailure, premiumBackupFailure);

      set(connectedNodes, connected);
      set(coolingDownNodes, cooling ?? {});
      set(failedToConnect, failed ?? {});
    }
    catch (error: unknown) {
      if (isRequestCancellation(error))
        return;

      notifyFailure(
        t('actions.session.periodic_query.error.title'),
        t('actions.session.periodic_query.error.message', {
          message: failureMessage(error),
        }),
      );
    }
    finally {
      set(periodicRunning, false);
    }
  };

  return {
    check,
  };
}
