<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import type { NetValueZoomRange } from '@/modules/dashboard/graph/net-value-stats';
import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import { RuiIcon, useRotkiTheme } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, nextTick, useTemplateRef } from 'vue';
import VChart from 'vue-echarts';
import { useI18n } from 'vue-i18n';
import { useRouter } from 'vue-router';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useDebounceFn } from '@/modules/core/common/async/scoped-timers';
import NetValueRateStatus from '@/modules/dashboard/graph/NetValueRateStatus.vue';
import { useNetValueChartConfig } from '@/modules/dashboard/graph/use-net-value-chart-config';
import { useNetValueEventHandlers } from '@/modules/dashboard/graph/use-net-value-event-handlers';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import NewGraphTooltipWrapper from '@/modules/statistics/NewGraphTooltipWrapper.vue';

const zoomRange = defineModel<NetValueZoomRange | undefined>('zoomRange');

const { chartData } = defineProps<{
  chartData: NetValueChartData;
}>();

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();

const chartContainer = useTemplateRef<HTMLElement>('chartContainer');
const chartInstance = useTemplateRef<InstanceType<typeof VChart>>('chartInstance');

const { isDark } = useRotkiTheme();

const { chartOption } = useNetValueChartConfig(() => chartData, zoomRange);

/**
 * Publishes the zoom, debounced: `datazoom` fires on every drag frame, so consumers would otherwise
 * recompute per frame rather than once the user settles on a range.
 */
const updateZoomRange = useDebounceFn((range: NetValueZoomRange | undefined) => {
  set(zoomRange, range);
}, 100);

const { setupChartEventHandlers, setupZoomToolHandler, tooltipData } = useNetValueEventHandlers({
  chartContainer,
  chartData: () => chartData,
  chartInstance,
  // Clicking a snapshot point opens the snapshot editor page for that timestamp.
  onHover: (timestamp: number, _balance: BigNumber) => {
    startPromise(router.push({ name: '/statistics/snapshots/[timestamp]', params: { timestamp: timestamp.toString() } }));
  },
  onZoomChange: (range: NetValueZoomRange | undefined) => {
    updateZoomRange(range);
  },
});

watchImmediate(isDark, () => {
  nextTick(setupChartEventHandlers);
});

watchImmediate(chartOption, () => {
  setupZoomToolHandler();
});

/** The hovered point's index in `chartData`; the axis pointer snaps to a point, so times match. */
const hoveredIndex = computed<number>(() => chartData.times.indexOf(Math.round(get(tooltipData).timestamp / 1000)));
const calendarDate = computed<string | undefined>(() => chartData.historical
  ? new Date(get(tooltipData).timestamp).toISOString().slice(0, 10)
  : undefined);
const hoveredEstimated = computed<boolean>(() => chartData.estimated?.[get(hoveredIndex)] === true);
/** When the stand-in rate of the hovered point was quoted; undefined when it is today's rate. */
const hoveredRateTime = computed<number | undefined>(() => chartData.rateTimes?.[get(hoveredIndex)]);

function resetZoom(): void {
  get(chartInstance)?.chart?.dispatchAction({ end: 100, start: 0, type: 'dataZoom' });
}

defineExpose({ resetZoom });
</script>

<template>
  <div
    ref="chartContainer"
    class="relative w-full h-full"
    data-testid="net-worth-chart"
  >
    <VChart
      ref="chartInstance"
      class="grow w-full h-72!"
      :option="chartOption"
      :update-options="{ notMerge: false }"
      autoresize
    />
  </div>

  <NewGraphTooltipWrapper :tooltip-option="tooltipData">
    <div class="text-rui-text-secondary text-xs mb-1">
      <DateDisplay
        v-if="!tooltipData.currentBalance"
        :timestamp="tooltipData.timestamp"
        :calendar-date="calendarDate"
        :no-time="chartData.historical"
        milliseconds
      />
      <template v-else>
        {{ t('net_worth_chart.current_balance') }}
      </template>
    </div>
    <div class="flex items-center gap-1">
      <FiatDisplay
        class="font-bold"
        :value="tooltipData.value"
      />
      <RuiIcon
        v-if="hoveredEstimated"
        name="lu-triangle-alert"
        size="14"
        color="warning"
        data-testid="net-worth-chart-tooltip-estimated-icon"
      />
    </div>
    <template v-if="hoveredEstimated">
      <i18n-t
        v-if="hoveredRateTime !== undefined"
        scope="global"
        keypath="net_worth_chart.estimated_at"
        tag="div"
        class="text-rui-text-secondary text-xs mt-1"
        data-testid="net-worth-chart-tooltip-estimated"
      >
        <template #date>
          <DateDisplay
            :timestamp="hoveredRateTime"
            no-time
          />
        </template>
      </i18n-t>
      <div
        v-else
        class="text-rui-text-secondary text-xs mt-1"
        data-testid="net-worth-chart-tooltip-estimated"
      >
        {{ chartData.historical ? t('net_worth_chart.partial_value') : t('net_worth_chart.estimated_today') }}
      </div>
    </template>
  </NewGraphTooltipWrapper>
  <NetValueRateStatus v-if="!chartData.historical" />
</template>
