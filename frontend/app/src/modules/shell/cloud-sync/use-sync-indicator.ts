import type { RuiIcons } from '@rotki/ui-library';
import type { DatabaseUploadProgress, DbUploadResult } from '@/modules/core/messaging/types';
import { useInterval, useIntervalFn, useNow, watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, readonly, type Ref, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useLogout } from '@/modules/auth/use-logout';
import { useBalancesLoading } from '@/modules/balances/use-balance-loading';
import { displayDateFormatter } from '@/modules/core/common/date-formatter';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { manualSyncActivity } from '@/modules/session/session.activity';
import { SYNC_DOWNLOAD, SYNC_UPLOAD, type SyncAction } from '@/modules/session/sync';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useSync } from '@/modules/session/use-session-sync';
import { useSetting } from '@/modules/settings/use-setting';
import { useTaskCenter } from '@/modules/task-center/use-task-center';

/** How often the cloud icon alternates while a sync is in flight, in milliseconds. */
const ICON_TICK = 600;

/** The upload phases worth animating; encrypting is too brief to be worth a moving icon. */
const ANIMATED_PHASES = ['compressing', 'uploading'];

/** How long automatic backups have to keep failing before it is critical, in seconds. */
export const BACKUP_FAILURE_CRITICAL_AFTER = 24 * 60 * 60;

/** How often the clock behind the critical threshold ticks, in milliseconds. */
const CLOCK_TICK = 60 * 1000;

interface UseSyncIndicatorReturn {
  /**
   * Whether automatic backups have been failing long enough that the user must act, while the
   * local database holds data that no backup has.
   *
   * @remarks
   * It reads only the failure streak the backend reports, never the transient upload status, so
   * dismissing the transient warning cannot hide it. A corrupt local database is critical at
   * once: no backup can succeed until the user acts.
   */
  backupCritical: ComputedRef<boolean>;
  /** Since when backups are failing and what to do about it, for the critical state. */
  backupCriticalMessage: ComputedRef<string>;
  /** Abandons the pending confirmation without syncing. */
  cancelSync: () => void;
  /** Whether the user's plan includes cloud backup. */
  cloudBackupAllowed: Ref<boolean>;
  /** Two-way binding for the confirmation's acknowledgement checkbox. */
  confirmChecked: Ref<boolean>;
  /** Whether the menu shows the confirmation in place of the sync buttons. */
  displaySyncConfirmation: Ref<boolean>;
  /** The animated cloud icon for the direction being synced. */
  icon: ComputedRef<RuiIcons>;
  /** Whether the pending sync pulls the remote database down over the local one. */
  isDownload: ComputedRef<boolean>;
  /** Whether a sync is running. */
  isSyncing: ComputedRef<boolean>;
  /** Whether the menu is open. */
  modelVisible: Ref<boolean>;
  /** Whether the sync settings submenu is open, which pins the menu open. */
  modelSyncSettingMenuOpen: Ref<boolean>;
  /** Whether a force sync is in flight from this menu. */
  pending: Readonly<Ref<boolean>>;
  /** Runs the confirmed sync, logging out afterwards when it replaced the local database. */
  performSync: () => Promise<void>;
  /**
   * Opens the confirmation for a direction, in place inside the open menu.
   *
   * @remarks
   * A sync overwrites one side wholesale, so nothing runs until {@link UseSyncIndicatorReturn.performSync}
   * is called from the confirmation. Closing the menu abandons it.
   */
  showConfirmation: (action: SyncAction) => void;
  /** The activator's tooltip, which reports failing backups ahead of anything else. */
  tooltip: ComputedRef<string>;
  /** How far the running upload has got, or undefined when none is running. */
  uploadProgress: Ref<DatabaseUploadProgress | undefined>;
  /** The icon for the current upload phase. */
  uploadProgressIcon: ComputedRef<RuiIcons>;
  /** The outcome of the last upload, or null when it succeeded or none has run. */
  uploadStatus: Ref<DbUploadResult | null>;
  /** Whether balances or token detection are loading, which holds back a sync. */
  waitingForBalances: Readonly<Ref<boolean>>;
}

/**
 * Drives the cloud sync menu: its icons and tooltip and the confirmation before a sync. A running
 * sync reports, and is cancelled, from its row in the dock.
 *
 * @returns the menu state and the actions its controls call
 */
export function useSyncIndicator(): UseSyncIndicatorReturn {
  const modelSyncSettingMenuOpen = shallowRef<boolean>(false);
  const modelVisible = shallowRef<boolean>(false);
  const pending = shallowRef<boolean>(false);

  const { t } = useI18n({ useScope: 'global' });

  const { allowed: cloudBackupAllowed } = useFeatureAccess(PremiumFeature.CLOUD_BACKUP);
  const {
    cancelSync,
    clearUploadStatus,
    confirmChecked,
    displaySyncConfirmation,
    forceSync,
    showSyncConfirmation,
    syncAction,
    uploadProgress,
    uploadStatus,
  } = useSync();
  const { useIsActive } = useTaskCenter();
  const { logout } = useLogout();
  const { loadingBalancesAndDetection: waitingForBalances } = useBalancesLoading();
  const { backupFailure } = storeToRefs(useSessionMetadataStore());
  const { capabilities } = storeToRefs(usePremiumStore());
  const dateDisplayFormat = useSetting('dateDisplayFormat');
  const now = useNow({ scheduler: tick => useIntervalFn(tick, CLOCK_TICK) });

  const isSyncing = useIsActive(manualSyncActivity.kind);

  const isDownload = computed<boolean>(() => get(syncAction) === SYNC_DOWNLOAD);

  const { counter, pause, resume } = useInterval(ICON_TICK, {
    controls: true,
    immediate: false,
  });

  const icon = computed<RuiIcons>(() => {
    const tick = get(counter) % 2 === 0;
    if (get(isDownload))
      return tick ? 'lu-cloud-download-2' : 'lu-cloud-download';

    return tick ? 'lu-cloud-upload-2' : 'lu-cloud-upload';
  });

  const uploadProgressIcon = computed<RuiIcons>(() => {
    const progress = get(uploadProgress);
    if (!progress)
      return 'lu-cloud';

    const tick = get(counter) % 2 === 0;

    switch (progress.type) {
      case 'compressing':
        return tick ? 'lu-folder-shrink-1' : 'lu-folder-shrink-2';
      case 'encrypting':
        return 'lu-shield';
      case 'uploading':
        return tick ? 'lu-cloud-upload-2' : 'lu-cloud-upload';
      default:
        return 'lu-cloud';
    }
  });

  /**
   * Only capabilities that loaded and allow no backups rule the critical state out. They fail to
   * load in the very outage that makes backups fail, which `cloudBackupAllowed` reads as no plan.
   */
  const planExcludesBackup = computed<boolean>(() => {
    const caps = get(capabilities);
    return caps !== undefined && (caps.maxBackupSizeMb ?? 0) === 0;
  });

  const backupCritical = computed<boolean>(() => {
    const failure = get(backupFailure);
    if (!failure || get(planExcludesBackup))
      return false;

    if (failure.reason === 'local_db_corrupt')
      return true;

    return get(now).getTime() / 1000 - failure.since > BACKUP_FAILURE_CRITICAL_AFTER;
  });

  function backupFailureHint(reason: string): string {
    switch (reason) {
      case 'server_error':
        return t('sync_indicator.backup_failing.reason.server_error');
      case 'authentication_failed':
        return t('sync_indicator.backup_failing.reason.authentication_failed');
      case 'local_db_corrupt':
        return t('sync_indicator.backup_failing.reason.local_db_corrupt');
      case 'export_failed':
        return t('sync_indicator.backup_failing.reason.export_failed');
      case 'backup_too_large':
        return t('sync_indicator.backup_failing.reason.backup_too_large');
      case 'size_discrepancy':
        return t('sync_indicator.backup_failing.reason.size_discrepancy');
      default:
        return t('sync_indicator.backup_failing.reason.unknown');
    }
  }

  const backupCriticalMessage = computed<string>(() => {
    const failure = get(backupFailure);
    if (!failure)
      return '';

    return t('sync_indicator.backup_failing.message', {
      date: displayDateFormatter.format(new Date(failure.since * 1000), get(dateDisplayFormat)),
      hint: backupFailureHint(failure.reason),
    });
  });

  const tooltip = computed<string>(() => {
    if (get(backupCritical))
      return `${t('sync_indicator.backup_failing.title')}: ${get(backupCriticalMessage)}`;

    if (!get(cloudBackupAllowed))
      return t('sync_indicator.cloud_backup_unavailable');

    if (get(uploadStatus)) {
      const title = t('sync_indicator.db_upload_result.title');
      const message = t('sync_indicator.db_upload_result.message', {
        reason: get(uploadStatus)?.message,
      });
      return `${title}: ${message}`;
    }
    return t('sync_indicator.menu_tooltip');
  });

  function showConfirmation(action: SyncAction): void {
    showSyncConfirmation(action);
  }

  async function performSync(): Promise<void> {
    if (get(syncAction) === SYNC_UPLOAD)
      clearUploadStatus();

    set(pending, true);
    await forceSync(logout);
    set(pending, false);
  }

  const runCounter = computed<boolean>(() => {
    if (get(pending))
      return true;

    const type = get(uploadProgress)?.type;
    return !!type && ANIMATED_PHASES.includes(type);
  });

  function stopSyncWhenItFinishes(current: boolean, previous: boolean): void {
    if (current !== previous && !current)
      cancelSync();
  }

  function animateWhileWorking(running: boolean): void {
    if (running)
      resume();
    else
      pause();
  }

  /** The confirmation lives in the menu, so closing the menu before confirming abandons it. */
  function abandonConfirmationOnClose(visible: boolean): void {
    if (!visible && !get(pending))
      cancelSync();
  }

  watch(isSyncing, stopSyncWhenItFinishes);
  watch(modelVisible, abandonConfirmationOnClose);
  watchImmediate(runCounter, animateWhileWorking);

  return {
    backupCritical,
    backupCriticalMessage,
    cancelSync,
    cloudBackupAllowed,
    confirmChecked,
    displaySyncConfirmation,
    icon,
    isDownload,
    isSyncing,
    modelSyncSettingMenuOpen,
    modelVisible,
    pending: readonly(pending),
    performSync,
    showConfirmation,
    tooltip,
    uploadProgress,
    uploadProgressIcon,
    uploadStatus,
    waitingForBalances,
  };
}
