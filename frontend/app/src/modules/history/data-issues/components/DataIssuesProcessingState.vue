<script setup lang="ts">
import type { DataIssuesProcessingSnapshot } from '@/modules/history/data-issues/use-data-issues-health';
import { RuiAlert, RuiButton, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FailureCause } from '@/modules/core/api/failure-cause';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';

const { status, variant = 'screen' } = defineProps<{
  /** Current processing readiness snapshot. */
  status: DataIssuesProcessingSnapshot;
  /** Rendering surface: full page empty state, compact side panel empty state, or inline banner above issues. */
  variant?: 'banner' | 'panel' | 'screen';
}>();

const emit = defineEmits<{
  process: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const hasDeterminateProgress = computed<boolean>(() =>
  status.progress !== undefined && status.progress.total > 0,
);

const progressPercentage = computed<number>(() => {
  if (!status.progress || status.progress.total <= 0)
    return 0;
  return Math.min(100, Math.round((status.progress.current / status.progress.total) * 100));
});

const phaseLabel = computed<string | undefined>(() => {
  if (status.phase === HistoricalBalanceProcessingPhase.BALANCES)
    return t('data_issues.processing.phase_balances');
  if (status.phase === HistoricalBalanceProcessingPhase.COST_BASIS)
    return t('data_issues.processing.phase_cost_basis');
  return undefined;
});

const subtitle = computed<string>(() => {
  if (status.active)
    return get(phaseLabel) ?? t('data_issues.processing.running_subtitle');
  if (status.costBasisStalledReason === FailureCause.RATE_LIMITED)
    return t('task_center.cost_basis_stalled.rate_limited');
  if (status.costBasisStalledReason === FailureCause.NETWORK)
    return t('task_center.cost_basis_stalled.network');
  if (status.costBasisStalledReason)
    return t('task_center.cost_basis_stalled.unknown');
  if (status.pendingDecodingCount > 0)
    return t('data_issues.processing.pending_decoding', { count: status.pendingDecodingCount }, status.pendingDecodingCount);
  if (!status.hasCompletedFirstPass)
    return t('data_issues.processing.unprocessed_subtitle');
  if (status.costBasisPending)
    return t('data_issues.processing.cost_basis_pending');
  return t('data_issues.processing.stale_subtitle');
});

const failureMessage = computed<string | undefined>(() => {
  if (!status.failed)
    return undefined;
  return status.failure
    ? t('data_issues.processing.failed', { message: status.failure })
    : t('data_issues.processing.failed_generic');
});
</script>

<template>
  <NoDataScreen
    v-if="variant === 'screen'"
    full
    icon="lu-clock"
    data-testid="data-issues-waiting-processing"
  >
    <template #title>
      {{ t('data_issues.empty.waiting_processing_title') }}
    </template>
    <div class="flex flex-col items-center gap-4">
      <span>{{ subtitle }}</span>

      <div
        v-if="status.active"
        class="flex flex-col items-center gap-2 w-full max-w-xs"
        data-testid="data-issues-processing-progress"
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
          v-if="hasDeterminateProgress && status.progress"
          class="text-caption text-rui-text-secondary tabular-nums"
        >
          {{ t('data_issues.processing.progress', { current: status.progress.current, total: status.progress.total }) }}
        </span>
      </div>

      <RuiButton
        v-else
        color="primary"
        data-testid="data-issues-process-now"
        @click="emit('process')"
      >
        {{ t('data_issues.processing.action') }}
      </RuiButton>

      <RuiAlert
        v-if="failureMessage"
        type="error"
        class="w-full text-left"
        data-testid="data-issues-process-failed"
      >
        {{ failureMessage }}
      </RuiAlert>

      <div
        v-else-if="status.notStarted"
        class="text-body-2 text-rui-warning"
        data-testid="data-issues-process-not-started"
      >
        {{ t('data_issues.processing.not_started') }}
      </div>
    </div>
  </NoDataScreen>

  <div
    v-else-if="variant === 'panel'"
    class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-3"
    data-testid="data-issues-panel-waiting-processing"
  >
    <RuiProgress
      v-if="status.active && !hasDeterminateProgress"
      variant="indeterminate"
      circular
      size="40"
      thickness="3"
      color="primary"
      data-testid="data-issues-panel-processing-progress"
    />
    <RuiIcon
      v-else
      size="48px"
      :color="status.failed ? 'error' : 'secondary'"
      :name="status.failed ? 'lu-circle-alert' : 'lu-clock'"
    />
    <div class="text-rui-text text-lg">
      {{ t('data_issues.empty.waiting_processing_title') }}
    </div>
    <div class="text-rui-text-secondary text-body-2">
      {{ subtitle }}
    </div>

    <div
      v-if="status.active && hasDeterminateProgress && status.progress"
      class="flex flex-col items-center gap-1.5 w-full max-w-56"
      data-testid="data-issues-panel-processing-progress"
    >
      <RuiProgress
        variant="determinate"
        color="primary"
        :value="progressPercentage"
        class="w-full"
      />
      <span class="text-caption text-rui-text-secondary tabular-nums">
        {{ t('data_issues.processing.progress', { current: status.progress.current, total: status.progress.total }) }}
      </span>
    </div>

    <RuiButton
      v-else-if="!status.active"
      size="sm"
      color="primary"
      data-testid="data-issues-panel-process-now"
      @click="emit('process')"
    >
      {{ t('data_issues.processing.action') }}
    </RuiButton>

    <div
      v-if="failureMessage"
      class="text-body-2 text-rui-error break-words"
      data-testid="data-issues-panel-process-failed"
    >
      {{ failureMessage }}
    </div>

    <div
      v-else-if="status.notStarted"
      class="text-body-2 text-rui-warning"
      data-testid="data-issues-panel-process-not-started"
    >
      {{ t('data_issues.processing.not_started') }}
    </div>
  </div>

  <RuiAlert
    v-else
    :type="status.failed ? 'error' : 'info'"
    data-testid="data-issues-processing-banner"
  >
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-col gap-1 min-w-0 flex-1">
        <span class="font-medium">{{ t('data_issues.empty.waiting_processing_title') }}</span>
        <span>{{ failureMessage ?? subtitle }}</span>
        <div
          v-if="status.active"
          class="flex items-center gap-2 mt-1"
          data-testid="data-issues-processing-progress"
        >
          <RuiProgress
            v-if="hasDeterminateProgress"
            variant="determinate"
            color="primary"
            :value="progressPercentage"
            class="max-w-48 flex-1"
          />
          <RuiProgress
            v-else
            variant="indeterminate"
            circular
            size="16"
            thickness="2"
            color="primary"
          />
          <span
            v-if="hasDeterminateProgress && status.progress"
            class="text-caption text-rui-text-secondary tabular-nums"
          >
            {{ t('data_issues.processing.progress', { current: status.progress.current, total: status.progress.total }) }}
          </span>
        </div>
        <span
          v-if="status.notStarted"
          class="text-caption text-rui-warning"
          data-testid="data-issues-process-not-started"
        >
          {{ t('data_issues.processing.not_started') }}
        </span>
      </div>

      <RuiButton
        v-if="!status.active"
        size="sm"
        variant="outlined"
        :color="status.failed ? 'error' : 'primary'"
        data-testid="data-issues-process-now"
        @click="emit('process')"
      >
        {{ t('data_issues.processing.action') }}
      </RuiButton>
    </div>
  </RuiAlert>
</template>
