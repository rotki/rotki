<script setup lang="ts">
import type { HistoricalBalanceProcessingProgress } from '@/modules/history/balances/use-historical-balance-processing-store';
import { RuiAlert, RuiButton, RuiProgress } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const { failure, phase, processing, processingState, progress, syncing = false } = defineProps<{
  /** Whether a processing run is active or reloading after completion. */
  processing: boolean;
  /** Whether history events are still syncing or post-processing. */
  syncing?: boolean;
  /** Current processing outcome for reporting not-started or failure messages. */
  processingState: ProcessingState;
  /** Failure reason when starting or running processing failed. */
  failure?: string;
  /** Active backend processing phase, if reported. */
  phase?: HistoricalBalanceProcessingPhase;
  /** Event progress of the active pass, if available. */
  progress?: HistoricalBalanceProcessingProgress;
}>();

const emit = defineEmits<{
  process: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const busy = computed<boolean>(() => processing || syncing);

const hasDeterminateProgress = computed<boolean>(() =>
  processing && progress !== undefined && progress.total > 0,
);

const progressPercentage = computed<number>(() => {
  if (!progress || progress.total <= 0)
    return 0;
  return Math.min(100, Math.round((progress.current / progress.total) * 100));
});

const phaseLabel = computed<string | undefined>(() => {
  if (phase === HistoricalBalanceProcessingPhase.BALANCES)
    return t('historical_balances.processing.phase_balances');
  if (phase === HistoricalBalanceProcessingPhase.COST_BASIS)
    return t('historical_balances.processing.phase_cost_basis');
  return undefined;
});

const message = computed<string>(() => {
  if (processing)
    return get(phaseLabel) ?? t('historical_balances.processing.running_message');
  if (syncing)
    return t('historical_balances.processing.syncing');
  return t('historical_balances.processing.waiting_message');
});

const failureMessage = computed<string | undefined>(() => {
  if (get(busy))
    return undefined;
  if (processingState === ProcessingState.FAILED)
    return t('historical_balances.processing.failed', { message: failure });
  if (processingState === ProcessingState.RUN_FAILED) {
    return failure
      ? t('historical_balances.processing.run_failed', { message: failure })
      : t('historical_balances.processing.run_failed_generic');
  }
  return undefined;
});
</script>

<template>
  <NoDataScreen
    icon="lu-clock"
    data-testid="historical-balances-waiting"
  >
    <template #title>
      {{ t('historical_balances.processing.waiting_title') }}
    </template>
    <div class="flex flex-col items-center gap-4">
      <span>
        {{ message }}
      </span>

      <div
        v-if="busy"
        class="flex flex-col items-center gap-2 w-full max-w-xs"
        data-testid="historical-balances-waiting-progress"
      >
        <RuiProgress
          v-if="hasDeterminateProgress"
          variant="determinate"
          color="primary"
          :value="progressPercentage"
          class="w-full"
        />
        <RuiProgress
          v-else
          variant="indeterminate"
          color="primary"
          class="w-full"
        />
        <span
          v-if="hasDeterminateProgress && progress"
          class="text-caption text-rui-text-secondary tabular-nums"
        >
          {{ t('historical_balances.processing.progress', { current: progress.current, total: progress.total }) }}
        </span>
      </div>

      <RuiButton
        v-else
        color="primary"
        data-testid="historical-balances-process"
        @click="emit('process')"
      >
        {{ t('historical_balances.processing.action') }}
      </RuiButton>

      <div
        v-if="!busy && processingState === ProcessingState.NOT_STARTED"
        class="text-body-2 text-rui-warning"
        data-testid="historical-balances-process-not-started"
      >
        {{ t('historical_balances.processing.not_started') }}
      </div>
      <RuiAlert
        v-else-if="failureMessage"
        type="error"
        class="w-full text-left"
        data-testid="historical-balances-process-failed"
      >
        {{ failureMessage }}
      </RuiAlert>
    </div>
  </NoDataScreen>
</template>
