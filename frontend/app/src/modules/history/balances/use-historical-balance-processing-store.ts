import type { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { ref } from 'vue';

export interface HistoricalBalanceProcessingProgress {
  readonly current: number;
  readonly total: number;
}

export const useHistoricalBalanceProcessingStore = defineStore('history/historical-balance-processing', () => {
  const historicalBalanceProcessingCompleted = ref<number>(0);
  const historicalBalanceProcessingFailed = ref<number>(0);
  const historicalBalanceProcessingProgressed = ref<number>(0);
  const currentBalanceDetectionCompleted = ref<number>(0);
  /** Whether a backend historical balance processing task is currently running. */
  const processingRunning = ref<boolean>(false);
  /** The pass the running processing reported last; absent while none runs. */
  const processingPhase = ref<HistoricalBalanceProcessingPhase>();
  /** Event progress of the active pass; absent while none runs or before the first frame. */
  const processingProgress = ref<HistoricalBalanceProcessingProgress>();
  /** Whether the last background processing pass ended in failure. */
  const processingFailed = ref<boolean>(false);
  /** Backend error message from the last failed processing pass, when provided. */
  const processingError = ref<string>();

  function notifyHistoricalBalanceProcessingStarted(): void {
    set(processingRunning, true);
    set(processingFailed, false);
    set(processingError, undefined);
  }

  function notifyHistoricalBalanceProcessingCompleted(): void {
    set(processingRunning, false);
    set(processingPhase, undefined);
    set(processingProgress, undefined);
    set(processingFailed, false);
    set(processingError, undefined);
    set(historicalBalanceProcessingCompleted, get(historicalBalanceProcessingCompleted) + 1);
  }

  /** Counts the progress reports of a running pass, which may have stored part of its results. */
  function notifyHistoricalBalanceProcessingProgressed(
    phase: HistoricalBalanceProcessingPhase,
    progress?: HistoricalBalanceProcessingProgress,
  ): void {
    set(processingRunning, true);
    set(processingPhase, phase);
    set(processingProgress, progress);
    set(processingFailed, false);
    set(processingError, undefined);
    set(historicalBalanceProcessingProgressed, get(historicalBalanceProcessingProgressed) + 1);
  }

  function notifyHistoricalBalanceProcessingFailed(error?: string): void {
    set(processingRunning, false);
    set(processingPhase, undefined);
    set(processingProgress, undefined);
    set(processingFailed, true);
    set(processingError, error);
    set(historicalBalanceProcessingFailed, get(historicalBalanceProcessingFailed) + 1);
  }

  function notifyHistoricalBalanceProcessingStopped(): void {
    set(processingRunning, false);
    set(processingPhase, undefined);
    set(processingProgress, undefined);
  }

  function clearHistoricalBalanceProcessingFailure(): void {
    set(processingFailed, false);
    set(processingError, undefined);
  }

  function notifyCurrentBalanceDetectionCompleted(): void {
    set(currentBalanceDetectionCompleted, get(currentBalanceDetectionCompleted) + 1);
  }

  return {
    clearHistoricalBalanceProcessingFailure,
    currentBalanceDetectionCompleted,
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
    historicalBalanceProcessingProgressed,
    notifyCurrentBalanceDetectionCompleted,
    notifyHistoricalBalanceProcessingCompleted,
    notifyHistoricalBalanceProcessingFailed,
    notifyHistoricalBalanceProcessingProgressed,
    notifyHistoricalBalanceProcessingStarted,
    notifyHistoricalBalanceProcessingStopped,
    processingError,
    processingFailed,
    processingPhase,
    processingProgress,
    processingRunning,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useHistoricalBalanceProcessingStore, import.meta.hot));
