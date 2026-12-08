<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { Zero } from '@rotki/common';
import { RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { buildBreakdownInspectRoute, PnlBreakdownTab } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import { buildPnlChartBars, type PnlChartData } from '@/modules/history/pnl/pnl-chart';

const {
  byMonth,
  fromTimestamp,
  profitCurrency,
  shouldShowAmount,
  toTimestamp,
} = defineProps<{
  byMonth: PnlBreakdownRow[];
  fromTimestamp?: number;
  profitCurrency: string;
  shouldShowAmount: boolean;
  toTimestamp?: number;
}>();

const emit = defineEmits<{
  'select-year': [year: string];
}>();

const MONTH_KEY_PATTERN = /^\d{4}-\d{2}$/;
const YEAR_KEY_PATTERN = /^\d{4}$/;

const { t } = useI18n({ useScope: 'global' });

const chartData = computed<PnlChartData>(() => buildPnlChartBars(byMonth));
const rowsByMonthKey = computed<Map<string, PnlBreakdownRow>>(
  () => new Map(byMonth.map(row => [row.key, row])),
);

function isMonthlyLinkBar(bar: PnlChartData['bars'][number]): boolean {
  return !get(chartData).groupedByYear && MONTH_KEY_PATTERN.test(bar.key);
}

function isYearlyButtonBar(bar: PnlChartData['bars'][number]): boolean {
  return get(chartData).groupedByYear && YEAR_KEY_PATTERN.test(bar.key);
}

function resolveMonthInspectRoute(bar: PnlChartData['bars'][number]): RouteLocationRaw {
  const row: PnlBreakdownRow = get(rowsByMonthKey).get(bar.key) ?? {
    basisRemoved: Zero,
    key: bar.key,
    numEvents: bar.numEvents,
    numUnpricedEvents: 0,
    proceeds: Zero,
    realizedPnl: bar.realizedPnl,
    taxfreePnl: bar.taxfreePnl,
    totalPnl: bar.totalPnl,
  };
  return buildBreakdownInspectRoute({
    fromTimestamp,
    row,
    tab: PnlBreakdownTab.MONTH,
    toTimestamp,
  });
}

function barAriaLabel(bar: PnlChartData['bars'][number]): string {
  if (!shouldShowAmount)
    return t('history.pnl.insights.bar_aria_label_private', { label: bar.label });

  const prefix = bar.totalPnl.isGreaterThan(0) ? '+' : '';
  return t('history.pnl.insights.bar_aria_label', {
    amount: `${prefix}${bar.totalPnl.toFixed(2)} ${profitCurrency}`,
    label: bar.label,
  });
}
</script>

<template>
  <section
    class="lg:col-span-2 flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
    data-testid="pnl-monthly-chart"
  >
    <div class="flex items-center justify-between gap-2">
      <h2 class="text-sm font-semibold text-rui-text">
        {{ chartData.groupedByYear ? t('history.pnl.insights.yearly_chart_title') : t('history.pnl.insights.monthly_chart_title') }}
      </h2>
      <span class="text-xs text-rui-text-secondary">
        {{ t('history.pnl.insights.chart_subtitle') }}
      </span>
    </div>

    <div
      v-if="chartData.bars.length === 0"
      class="flex items-center justify-center h-44 text-sm text-rui-text-secondary"
      data-testid="pnl-chart-empty"
    >
      {{ t('history.pnl.insights.chart_empty') }}
    </div>

    <div
      v-else-if="!shouldShowAmount"
      class="flex items-center justify-center h-44 text-rui-text-secondary"
      data-testid="pnl-chart-private"
    >
      <RuiIcon
        name="lu-eye-off"
        size="24"
      />
    </div>

    <div
      v-else
      class="mt-2 overflow-x-auto"
      data-testid="pnl-chart-bars"
    >
      <div
        class="flex flex-col gap-1.5 min-w-full w-max"
        data-testid="pnl-chart-scroll-content"
      >
        <div class="relative flex items-center gap-1.5">
          <div
            class="pointer-events-none absolute inset-x-0 top-1/2 -translate-y-1/2 h-px bg-rui-divider"
            aria-hidden="true"
            data-testid="pnl-chart-zero-baseline"
          />
          <RuiTooltip
            v-for="bar in chartData.bars"
            :key="bar.key"
            :open-delay="100"
            class="relative z-10 flex-1 min-w-7 flex justify-center"
            :data-testid="`pnl-chart-bar-${bar.key}`"
          >
            <template #activator>
              <RouterLink
                v-if="isMonthlyLinkBar(bar)"
                :to="resolveMonthInspectRoute(bar)"
                :aria-label="barAriaLabel(bar)"
                class="h-36 w-6 sm:w-7 grid grid-rows-2 justify-items-center cursor-pointer rounded focus-visible:outline-2 focus-visible:outline-rui-primary"
                data-testid="pnl-chart-bar-track"
              >
                <div
                  v-if="bar.isPositive && bar.heightPercent > 0"
                  class="row-start-1 self-end w-full rounded-t bg-rui-success/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-positive"
                />
                <div
                  v-if="!bar.isPositive && bar.heightPercent > 0"
                  class="row-start-2 self-start w-full rounded-b bg-rui-error/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-negative"
                />
              </RouterLink>
              <button
                v-else-if="isYearlyButtonBar(bar)"
                type="button"
                :aria-label="barAriaLabel(bar)"
                class="h-36 w-6 sm:w-7 grid grid-rows-2 justify-items-center cursor-pointer rounded focus-visible:outline-2 focus-visible:outline-rui-primary"
                data-testid="pnl-chart-bar-track"
                @click="emit('select-year', bar.key)"
              >
                <div
                  v-if="bar.isPositive && bar.heightPercent > 0"
                  class="row-start-1 self-end w-full rounded-t bg-rui-success/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-positive"
                />
                <div
                  v-if="!bar.isPositive && bar.heightPercent > 0"
                  class="row-start-2 self-start w-full rounded-b bg-rui-error/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-negative"
                />
              </button>
              <div
                v-else
                tabindex="0"
                role="img"
                :aria-label="barAriaLabel(bar)"
                class="h-36 w-6 sm:w-7 grid grid-rows-2 justify-items-center cursor-default rounded focus-visible:outline-2 focus-visible:outline-rui-primary"
                data-testid="pnl-chart-bar-track"
              >
                <div
                  v-if="bar.isPositive && bar.heightPercent > 0"
                  class="row-start-1 self-end w-full rounded-t bg-rui-success/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-positive"
                />
                <div
                  v-if="!bar.isPositive && bar.heightPercent > 0"
                  class="row-start-2 self-start w-full rounded-b bg-rui-error/80 transition-all"
                  :style="{ height: `${bar.heightPercent}%` }"
                  data-testid="pnl-bar-negative"
                />
              </div>
            </template>
            <div class="flex flex-col gap-1 text-xs tabular-nums">
              <div class="font-semibold">
                {{ bar.label }}
              </div>
              <div class="flex items-center justify-between gap-3">
                <span>{{ t('history.pnl.insights.tooltip_taxable') }}</span>
                <FiatDisplay
                  :value="bar.realizedPnl"
                  :currency="profitCurrency"
                  pnl
                />
              </div>
              <div
                v-if="!bar.taxfreePnl.isZero()"
                class="flex items-center justify-between gap-3"
                data-testid="pnl-chart-tooltip-taxfree"
              >
                <span>{{ t('history.pnl.insights.tooltip_taxfree') }}</span>
                <FiatDisplay
                  :value="bar.taxfreePnl"
                  :currency="profitCurrency"
                  pnl
                />
              </div>
              <div
                v-if="!bar.taxfreePnl.isZero()"
                class="flex items-center justify-between gap-3 border-t border-rui-divider pt-1 font-medium"
                data-testid="pnl-chart-tooltip-total"
              >
                <span>{{ t('history.pnl.insights.tooltip_total') }}</span>
                <FiatDisplay
                  :value="bar.totalPnl"
                  :currency="profitCurrency"
                  pnl
                />
              </div>
              <div class="text-rui-text-secondary">
                {{ t('history.pnl.insights.tooltip_events', { count: bar.numEvents }, bar.numEvents) }}
              </div>
            </div>
          </RuiTooltip>
        </div>
        <div class="flex items-start gap-1.5">
          <span
            v-for="bar in chartData.bars"
            :key="bar.key"
            class="flex-1 min-w-7 text-center text-xs text-rui-text-secondary truncate"
          >
            {{ bar.shortLabel }}
          </span>
        </div>
      </div>
    </div>
  </section>
</template>
