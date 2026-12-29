import type { BackendOptions } from '@shared/ipc';
import type { LogLevel } from '@shared/log-level';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type DeepReadonly, onMounted, readonly, type Ref, ref, shallowRef } from 'vue';
import { deleteBackendUrl, getBackendUrl } from '@/modules/auth/account-management';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { getDefaultLogLevel, logger, setLevel } from '@/modules/core/common/logging/logging';
import { useMainStore } from '@/modules/core/common/use-main-store';
import { useControl } from '@/modules/core/control/use-control';
import { clearUserOptions, loadUserOptions, saveUserOptions } from '@/modules/shell/app/backend-options';
import { isRendererRecovering } from '@/modules/shell/app/renderer-recovery';
import { useBackendConnection } from '@/modules/shell/app/use-backend-connection';
import { useInterop } from '@/modules/shell/app/use-electron-interop';
import { useWebsocketConnection } from '@/modules/shell/app/use-websocket-connection';

/**
 * What a restart request actually did, so a caller reporting an outcome can tell the
 * difference between the three.
 *
 * `unavailable` is not a failure: the plain web build serves no control endpoint, so
 * there is nothing to restart and never was. Reporting it as an error would turn that
 * deployment's normal state into one.
 */
export const BackendRestartStatus = {
  failed: 'failed',
  restarted: 'restarted',
  unavailable: 'unavailable',
} as const;

export type BackendRestartStatus = (typeof BackendRestartStatus)[keyof typeof BackendRestartStatus];

export interface BackendRestartResult {
  status: BackendRestartStatus;
  /** The supervisor's own message. Only set on `failed`, for display. */
  message?: string;
}

interface UseBackendManagementReturn {
  applyUserOptions: (config: Partial<BackendOptions>, skipRestart: boolean) => Promise<void>;
  modelLogLevel: Ref<LogLevel>;
  defaultLogLevel: ComputedRef<LogLevel>;
  defaultLogDirectory: Readonly<Ref<string>>;
  options: ComputedRef<Partial<BackendOptions>>;
  fileConfig: DeepReadonly<Ref<Partial<BackendOptions>>>;
  saveOptions: (opts: Partial<BackendOptions>) => Promise<void>;
  resetOptions: () => Promise<void>;
  restartBackend: (forceRestart?: boolean) => Promise<BackendRestartResult>;
  resetSessionBackend: () => Promise<void>;
  setupBackend: () => Promise<void>;
  backendChanged: (url: string | null) => Promise<void>;
}

export function useBackendManagement(loaded: () => void = () => {}): UseBackendManagementReturn {
  const interop = useInterop();
  const store = useMainStore();
  const { connected, connectionEnabled } = storeToRefs(store);
  const { setConnected } = store;
  const { connect } = useBackendConnection();
  const { setConnectionEnabled: setWsConnectionEnabled } = useWebsocketConnection();
  const { probe: controlProbe, restart: controlRestart } = useControl();

  const defaultLogLevel = computed<LogLevel>(() => getDefaultLogLevel());
  const modelLogLevel = ref<LogLevel>(get(defaultLogLevel));
  const userOptions = ref<Partial<BackendOptions>>({});
  const fileConfig = ref<Partial<BackendOptions>>({});
  const defaultLogDirectory = shallowRef<string>('');
  const options = computed<Partial<BackendOptions>>(() => ({
    ...get(userOptions),
    ...get(fileConfig),
  }));

  const restartBackendWithOptions = async (options: Partial<BackendOptions>, forceRestart = false): Promise<void> => {
    setConnected(false);
    await interop.restartBackend(options, forceRestart);
    set(connectionEnabled, true);
    setWsConnectionEnabled(true);
    connect();
  };

  const load = async (): Promise<void> => {
    if (!interop.isPackaged)
      return;

    set(userOptions, loadUserOptions());
    set(fileConfig, await interop.config(false));
    const { logDirectory } = await interop.config(true);
    if (logDirectory)
      set(defaultLogDirectory, logDirectory);
  };

  const applyUserOptions = async (config: Partial<BackendOptions>, skipRestart = false): Promise<void> => {
    saveUserOptions(config);
    set(userOptions, config);
    const resolvedLevel = get(options).loglevel;
    setLevel(resolvedLevel);
    if (resolvedLevel && interop.isPackaged) {
      interop.setLogLevel(resolvedLevel);
    }
    if (!skipRestart) {
      await restartBackendWithOptions(get(options), true);
    }
  };

  const saveOptions = async (opts: Partial<BackendOptions>): Promise<void> => {
    const { dataDirectory, logDirectory, loglevel } = get(userOptions);
    const updatedOptions = {
      dataDirectory,
      logDirectory,
      loglevel,
      ...opts,
    };
    await applyUserOptions(updatedOptions);
  };

  const resetOptions = async (): Promise<void> => {
    clearUserOptions();
    set(userOptions, {});
    await restartBackendWithOptions(get(options), true);
  };

  /**
   * Restart the backend on whichever runtime this is, and say what happened.
   *
   * The runtime is the caller's business only in that it decides whether a restart is
   * possible at all: Electron drives its managed process, Docker goes through
   * `/_control`, and the plain web build has neither. Callers get one contract for all
   * three.
   *
   * A failure is reported rather than thrown. Every caller follows a restart with a
   * reconnect and some session settling, so throwing would strand the UI mid-sequence -
   * but swallowing it, as this did, let a flow report success after a restart that never
   * happened, leaving the backend holding data it was supposed to reload.
   *
   * A resolved `restarted` means the connection is already back, so no caller needs to wait on
   * readiness afterwards; `unavailable` means nothing was restarted at all, which is how the plain
   * web build has always behaved and is not a failure.
   */
  const restartBackend = async (forceRestart = false): Promise<BackendRestartResult> => {
    if (interop.isPackaged) {
      await load();
      try {
        await restartBackendWithOptions(get(options), forceRestart);
      }
      catch (error: unknown) {
        logger.error(error);
        return { message: getErrorMessage(error), status: BackendRestartStatus.failed };
      }
      return { status: BackendRestartStatus.restarted };
    }

    if (!await controlProbe())
      return { status: BackendRestartStatus.unavailable };

    setConnected(false);
    let result: BackendRestartResult = { status: BackendRestartStatus.restarted };
    try {
      await controlRestart();
    }
    catch (error: unknown) {
      logger.error(error);
      result = { message: getErrorMessage(error), status: BackendRestartStatus.failed };
    }
    set(connectionEnabled, true);
    setWsConnectionEnabled(true);
    connect();
    return result;
  };

  const resetSessionBackend = async (): Promise<void> => {
    const { sessionOnly } = getBackendUrl();
    if (sessionOnly && !isRendererRecovering()) {
      deleteBackendUrl();
      await restartBackend(true);
    }
  };

  const backendChanged = async (url: string | null): Promise<void> => {
    setConnected(false);
    if (!url)
      await restartBackend(true);

    connect(url);
  };

  const setupBackend = async (): Promise<void> => {
    if (get(connected))
      return;

    const { sessionOnly, url } = getBackendUrl();
    if (isRendererRecovering()) {
      connect(url || undefined);
      return;
    }
    if (!!url && !sessionOnly) {
      await backendChanged(url);
    }
    else if (interop.isPackaged) {
      await restartBackend();
    }

    if (!interop.isPackaged)
      connect();
  };

  onMounted(() => {
    load()
      .then(() => {
        loaded();
        setLevel(get(options).loglevel);
      })
      .catch(error => logger.error(error));
  });

  return {
    applyUserOptions,
    backendChanged,
    defaultLogDirectory: readonly(defaultLogDirectory),
    defaultLogLevel,
    fileConfig: readonly(fileConfig),
    modelLogLevel,
    options,
    resetOptions,
    resetSessionBackend,
    restartBackend,
    saveOptions,
    setupBackend,
  };
}
