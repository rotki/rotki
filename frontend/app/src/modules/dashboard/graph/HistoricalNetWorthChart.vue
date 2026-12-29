<script setup lang="ts">
import { RuiButton, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import NetWorthChart from '@/modules/dashboard/graph/NetWorthChart.vue';
import HistoricalPriceGaps from '@/modules/statistics/net-worth/HistoricalPriceGaps.vue';
import { useHistoricalNetWorth } from '@/modules/statistics/net-worth/use-historical-net-worth';

const { startingDate } = defineProps<{
  /** First day to display, in Unix seconds. */
  startingDate: number;
}>();

const { t } = useI18n({ useScope: 'global' });
const chart = useTemplateRef<InstanceType<typeof NetWorthChart>>('chart');

const { chartData, error, incomplete, loading, missing, refresh } = useHistoricalNetWorth(true, () => startingDate);

const hasValues = computed<boolean>(() => {
  const { data, missingValues } = get(chartData);
  return data.some((_, index) => !missingValues?.[index]);
});

function resetZoom(): void {
  get(chart)?.resetZoom();
}

defineExpose({ refresh, resetZoom });
</script>

<template>
  <div
    class="flex flex-col gap-1"
    data-testid="historical-net-worth-chart"
    :aria-busy="loading"
  >
    <div
      v-if="error"
      class="flex flex-col gap-3 items-center justify-center h-72 px-4 text-center text-rui-text-secondary text-caption"
      role="alert"
    >
      {{ t('overall_balances.net_value_error') }}
      <span class="break-words">{{ error }}</span>
      <RuiButton
        size="sm"
        color="primary"
        variant="outlined"
        data-testid="historical-net-worth-retry"
        :loading="loading"
        @click="refresh()"
      >
        {{ t('common.actions.retry') }}
      </RuiButton>
    </div>
    <template v-else>
      <div
        v-if="hasValues"
        class="relative"
      >
        <NetWorthChart
          ref="chart"
          :chart-data="chartData"
        />
        <RuiProgress
          v-if="loading"
          class="absolute top-0"
          color="primary"
          variant="indeterminate"
        />
      </div>
      <div
        v-else
        class="flex flex-col items-center justify-center h-72 gap-3 text-caption text-rui-text-secondary"
        role="status"
      >
        <template v-if="loading">
          <RuiProgress
            circular
            variant="indeterminate"
            color="primary"
            size="24"
            thickness="2"
          />
          {{ t('balance_view.loading') }}
        </template>
        <template v-else>
          {{ chartData.times.length > 0 ? t('net_worth_chart.history_unpriced') : t('net_worth_chart.history_empty') }}
        </template>
      </div>
      <p
        v-if="incomplete"
        class="flex items-center gap-1 px-2 text-xs text-rui-text-secondary"
        role="status"
      >
        <RuiIcon
          name="lu-triangle-alert"
          color="warning"
          size="14"
        />
        {{ t('net_worth_chart.history_incomplete') }}
      </p>
    </template>
    <HistoricalPriceGaps
      :key="startingDate"
      :missing="missing"
    />
    <p class="flex items-center gap-1 px-2 text-xs text-rui-text-secondary">
      <RuiIcon
        name="lu-info"
        size="14"
      />
      {{ t('net_worth_chart.history_coverage') }}
    </p>
  </div>
</template>
