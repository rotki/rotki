<script setup lang="ts">
import type { SourceKind } from '@/modules/dashboard/holdings/core/holdings-types';
import { Zero } from '@rotki/common';
import { RuiButton, RuiCard, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useBalancesLoading } from '@/modules/balances/use-balance-loading';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useBalanceView } from '@/modules/balances/view/use-balance-view';
import HistoricalNetWorthChart from '@/modules/dashboard/graph/HistoricalNetWorthChart.vue';
import NetValueRateStatus from '@/modules/dashboard/graph/NetValueRateStatus.vue';
import NetWorthChart from '@/modules/dashboard/graph/NetWorthChart.vue';
import { useNetValueTimeframe } from '@/modules/dashboard/graph/use-net-value-timeframe';
import AssetsBySource from '@/modules/dashboard/holdings/components/AssetsBySource.vue';
import NetWorthHeadline from '@/modules/dashboard/NetWorthHeadline.vue';
import SnapshotActionButton from '@/modules/dashboard/SnapshotActionButton.vue';
import { useNetWorthLoading } from '@/modules/dashboard/use-net-worth-loading';
import TimeframeSelector from '@/modules/statistics/TimeframeSelector.vue';
import { useStatisticsDataFetching } from '@/modules/statistics/use-statistics-data-fetching';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

const selectedKind = defineModel<SourceKind | undefined>('selectedKind');

const { t } = useI18n({ useScope: 'global' });

const netWorthChart = useTemplateRef<InstanceType<typeof NetWorthChart | typeof HistoricalNetWorthChart>>('netWorthChart');

const statisticsStore = useStatisticsStore();
const refreshState = useBalanceRefreshState();

const { available: viewAvailable, isHistory } = useBalanceView();
const { loadingBlockchainBalances: isLoading } = useBalancesLoading();

const loadingNetWorth = useNetWorthLoading();

/** A cached total on screen before the first load settled: the last known value, still updating. */
const provisional = computed<boolean>(() => !refreshState.firstLoadSettled);

/**
 * Whether the delta and the chart have a total worth drawing.
 *
 * @remarks
 * A refresh can temporarily leave the portfolio incomplete. Keep the delta muted and the live
 * point off the chart until it settles. Saved snapshots remain available throughout.
 */
const isBusy = computed<boolean>(() => get(loadingNetWorth) || get(provisional) || get(isLoading));

const { fetchNetValue } = useStatisticsDataFetching();

const retrying = shallowRef<boolean>(false);

async function retryNetValue(): Promise<void> {
  set(retrying, true);
  try {
    await fetchNetValue();
  }
  finally {
    set(retrying, false);
  }
}

const { balanceDelta, modelZoomRange, percentage, setTimeframe, startingDate, timeframe, timeframeData, visibleTimeframes } = useNetValueTimeframe({
  livePending: isBusy,
  onTimeframeChange: () => get(netWorthChart)?.resetZoom(),
});

/** Keep saved points interactive while the appended live balance is still incomplete. */
const showSnapshots = computed<boolean>(() => get(isBusy) && get(timeframeData).snapshotCount > 0);

/** Some snapshots are converted at a stand-in rate while their own day's rate is not known yet. */
const hasEstimates = computed<boolean>(() => !get(isHistory) && get(timeframeData).estimated?.some(Boolean) === true);
</script>

<template>
  <RuiCard
    class="overall-balances"
    :class="{ 'border-rui-primary!': isHistory }"
    :class-names="{ content: 'grid grid-cols-1 lg:grid-cols-12 p-2 gap-4 overflow-hidden' }"
  >
    <NetWorthHeadline
      class="lg:col-span-4 lg:px-4 lg:pt-4"
      :balance-delta="isHistory ? Zero : balanceDelta"
      :percentage="isHistory ? '-' : percentage"
      :loading-net-worth="loadingNetWorth"
      :busy="isBusy"
      :provisional="provisional"
      :approximate="hasEstimates"
    />
    <div class="lg:col-span-8 lg:row-span-2 flex flex-col">
      <div class="flex justify-start lg:justify-end items-center md:pt-4 gap-4">
        <TimeframeSelector
          :model-value="timeframe"
          :visible-timeframes="visibleTimeframes"
          @update:model-value="setTimeframe($event)"
        />

        <SnapshotActionButton v-if="!isHistory" />
      </div>
      <HistoricalNetWorthChart
        v-if="isHistory"
        ref="netWorthChart"
        :starting-date="startingDate"
      />
      <div
        v-else
        class="flex flex-col gap-1"
      >
        <div class="relative">
          <NetWorthChart
            ref="netWorthChart"
            v-model:zoom-range="modelZoomRange"
            :chart-data="timeframeData"
          />
          <div
            v-if="showSnapshots && !statisticsStore.netValueError"
            class="pointer-events-none absolute top-1 end-2 flex items-center gap-1 bg-rui-surface/90 px-2 py-1 rounded text-xs text-rui-text-secondary"
            data-testid="net-value-updating"
            role="status"
          >
            <RuiProgress
              circular
              variant="indeterminate"
              color="primary"
              size="14"
              thickness="2"
            />
            {{ t('overall_balances.loading') }}
          </div>
          <div
            v-else-if="isBusy && !showSnapshots"
            class="absolute top-0 h-full w-full flex flex-col gap-3 items-center justify-center text-caption text-rui-text-secondary bg-rui-surface/80 dark:bg-rui-surface/90 z-6"
          >
            <RuiProgress
              circular
              variant="indeterminate"
              color="primary"
              size="24"
              thickness="2"
            />
            {{ t('overall_balances.loading') }}
          </div>
          <div
            v-else-if="statisticsStore.netValueError"
            class="absolute top-0 h-full w-full flex flex-col gap-3 items-center justify-center px-4 text-center bg-rui-surface/80 dark:bg-rui-surface/90 z-6"
            data-testid="net-value-error"
          >
            <div class="text-rui-text-secondary text-caption">
              {{ t('overall_balances.net_value_error') }}
            </div>
            <div class="text-rui-text-secondary text-caption break-all">
              {{ statisticsStore.netValueError }}
            </div>
            <RuiButton
              size="sm"
              color="primary"
              variant="outlined"
              data-testid="net-value-retry"
              :loading="retrying"
              @click="retryNetValue()"
            >
              {{ t('common.actions.retry') }}
            </RuiButton>
          </div>
        </div>
        <NetValueRateStatus />
        <p
          v-if="viewAvailable"
          class="flex items-center gap-1 px-2 text-xs text-rui-text-secondary"
          data-testid="overall-balances-chart-queried"
        >
          <RuiIcon
            name="lu-info"
            size="14"
          />
          {{ t('balance_view.chart_live') }}
        </p>
      </div>
    </div>
    <AssetsBySource
      v-model:selected-kind="selectedKind"
      class="lg:col-span-4 lg:col-start-1 lg:row-start-2 lg:px-4 lg:pb-4 self-start"
    />
  </RuiCard>
</template>
