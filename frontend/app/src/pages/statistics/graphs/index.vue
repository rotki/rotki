<script setup lang="ts">
import { RuiButton, RuiButtonGroup, RuiCard, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { ref, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import HistoricalNetWorthChart from '@/modules/dashboard/graph/HistoricalNetWorthChart.vue';
import { useNetValueTimeframe } from '@/modules/dashboard/graph/use-net-value-timeframe';
import { PremiumStatistics } from '@/modules/premium/premium';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';
import StatisticPlaceholder from '@/modules/statistics/StatisticPlaceholder.vue';
import TimeframeSelector from '@/modules/statistics/TimeframeSelector.vue';
import { useStatisticsDataFetching } from '@/modules/statistics/use-statistics-data-fetching';

definePage({
  meta: {
    nav: { labelKey: msg.$t('navigation_menu.statistics_sub.graphs'), icon: 'lu-chart-line', parent: '/statistics/', order: 10, drawer: 'statistics-graph' },
    noteLocation: NoteLocation.STATISTICS,
  },
});

const { t } = useI18n({ useScope: 'global' });

const view = ref<'overview' | 'history'>('overview');
const chart = useTemplateRef<InstanceType<typeof HistoricalNetWorthChart>>('chart');
const refreshing = ref<boolean>(false);

const { allowed } = useFeatureAccess(PremiumFeature.GRAPHS_VIEW);
const { setTimeframe, startingDate, timeframe, visibleTimeframes } = useNetValueTimeframe({
  onTimeframeChange: () => get(chart)?.resetZoom(),
});
const { fetchNetValue } = useStatisticsDataFetching();

async function refresh(): Promise<void> {
  set(refreshing, true);
  try {
    if (get(view) === 'history')
      await get(chart)?.refresh();
    else
      await fetchNetValue();
  }
  finally {
    set(refreshing, false);
  }
}
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.statistics'), t('navigation_menu.statistics_sub.graphs')]">
    <template
      v-if="allowed"
      #buttons
    >
      <RuiButtonGroup
        v-model="view"
        variant="segmented"
        required
      >
        <RuiButton
          model-value="overview"
          data-testid="graphs-overview"
        >
          {{ t('historical_net_worth.graphs') }}
        </RuiButton>
        <RuiButton
          model-value="history"
          data-testid="graphs-history"
        >
          {{ t('historical_net_worth.title') }}
        </RuiButton>
      </RuiButtonGroup>
      <RuiButton
        variant="outlined"
        color="primary"
        :loading="refreshing"
        data-testid="refresh-graphs"
        @click="refresh()"
      >
        <template #prepend>
          <RuiIcon name="lu-refresh-cw" />
        </template>
        {{ t('common.refresh') }}
      </RuiButton>
    </template>
    <StatisticPlaceholder v-if="!allowed" />
    <PremiumStatistics v-else-if="view === 'overview'" />
    <RuiCard v-else>
      <div class="flex flex-wrap items-center justify-between gap-2 mb-4">
        <h2 class="text-base font-semibold">
          {{ t('historical_net_worth.title') }}
        </h2>
        <TimeframeSelector
          :model-value="timeframe"
          :visible-timeframes="visibleTimeframes"
          @update:model-value="setTimeframe($event)"
        />
      </div>
      <HistoricalNetWorthChart
        ref="chart"
        :starting-date="startingDate"
      />
    </RuiCard>
  </TablePageLayout>
</template>
