import type { DatabaseUploadProgress, DbUploadResult } from '../types/shared-types';
import type { StateHandler } from '@/modules/core/messaging/interfaces';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { createStateHandler } from '@/modules/core/messaging/utils';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useSync } from '@/modules/session/use-session-sync';
import { useSyncActivity } from '@/modules/session/use-sync-activity';

export function createDbUploadResultHandler(): StateHandler<DbUploadResult> {
  const { uploadProgress, uploadStatus, uploadStatusAlreadyHandled } = useSync();
  const { onResult } = useSyncActivity();
  const { backupFailure } = storeToRefs(useSessionMetadataStore());

  return createStateHandler<DbUploadResult>((data) => {
    set(uploadProgress, undefined);
    onResult(data);

    if (data.uploaded) {
      set(uploadStatus, undefined);
      set(uploadStatusAlreadyHandled, false);
      // the backend ended the failure streak, so don't wait for the next periodic query
      set(backupFailure, undefined);
    }
    else {
      if (get(uploadStatusAlreadyHandled))
        return;

      set(uploadStatus, data);
      set(uploadStatusAlreadyHandled, true);
    }
  });
}

export function createDbUploadProgressHandler(): StateHandler<DatabaseUploadProgress> {
  const { uploadProgress } = useSync();
  const { onProgress } = useSyncActivity();

  return createStateHandler<DatabaseUploadProgress>((data) => {
    set(uploadProgress, data);
    onProgress(data);
  });
}
