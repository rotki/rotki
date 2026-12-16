<script setup lang="ts">
import type { HistoricalBalanceProcessingProgress } from '@/modules/history/balances/use-historical-balance-processing-store';
import { RuiAlert, RuiButton, RuiProgress } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const { failure, processing, processingState, progress } = defineProps<{
  /** Whether a processing run is active (triggered here or already running in the background). */
  processing: boolean;
  /** Local trigger outcome for reporting not-started or failure messages. */
  processingState: ProcessingState;
  /** Failure reason when starting processing failed. */
  failure?: string;
  /** Event progress of the active pass, if available. */
  progress?: HistoricalBalanceProcessingProgress;
}>();

const emit = defineEmits<{
  process: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const hasDeterminateProgress = computed<boolean>(() =>
  progress !== undefined && progress.total > 0,
);

const progressPercentage = computed<number>(() => {
  if (!progress || progress.total <= 0)
    return 0;
  return Math.min(100, Math.round((progress.current / progress.total) * 100));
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
        {{ processing ? t('historical_balances.processing.running_message') : t('historical_balances.processing.waiting_message') }}
      </span>

      <div
        v-if="processing"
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
        v-if="processingState === ProcessingState.NOT_STARTED"
        class="text-body-2 text-rui-warning"
        data-testid="historical-balances-process-not-started"
      >
        {{ t('historical_balances.processing.not_started') }}
      </div>
      <RuiAlert
        v-else-if="processingState === ProcessingState.FAILED"
        type="error"
        class="w-full text-left"
        data-testid="historical-balances-process-failed"
      >
        {{ t('historical_balances.processing.failed', { message: failure }) }}
      </RuiAlert>
    </div>
  </NoDataScreen>
</template>
