<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { buildBreakdownInspectRoute, PnlBreakdownTab } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import { buildPnlChartBars, type PnlChartBar, type PnlChartData } from '@/modules/history/pnl/pnl-chart';

type BarTrackProps =
  | { to: RouteLocationRaw }
  | { onClick: () => void; type: 'button' }
  | { role: 'img'; tabindex: '0' };

interface ChartBarEntry {
  ariaLabel: string;
  bar: PnlChartBar;
  interactive: boolean;
  trackComponent: 'button' | 'div' | 'RouterLink';
  trackProps: BarTrackProps;
}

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

const barEntries = computed<ChartBarEntry[]>(() => {
  const { bars, groupedByYear } = get(chartData);
  return bars.map(bar => buildBarEntry(bar, groupedByYear));
});

function barAriaLabel(bar: PnlChartBar): string {
  const prefix = bar.totalPnl.isGreaterThan(0) ? '+' : '';
  return t('history.pnl.insights.bar_aria_label', {
    amount: `${prefix}${bar.totalPnl.toFixed(2)} ${profitCurrency}`,
    label: bar.label,
  });
}

function buildBarEntry(bar: PnlChartBar, groupedByYear: boolean): ChartBarEntry {
  const ariaLabel = barAriaLabel(bar);

  if (!groupedByYear && MONTH_KEY_PATTERN.test(bar.key)) {
    return {
      ariaLabel,
      bar,
      interactive: true,
      trackComponent: 'RouterLink',
      trackProps: {
        to: buildBreakdownInspectRoute({
          fromTimestamp,
          rowKey: bar.key,
          tab: PnlBreakdownTab.MONTH,
          toTimestamp,
        }),
      },
    };
  }

  if (groupedByYear && YEAR_KEY_PATTERN.test(bar.key)) {
    return {
      ariaLabel,
      bar,
      interactive: true,
      trackComponent: 'button',
      trackProps: {
        onClick: () => emit('select-year', bar.key),
        type: 'button',
      },
    };
  }

  return {
    ariaLabel,
    bar,
    interactive: false,
    trackComponent: 'div',
    trackProps: {
      role: 'img',
      tabindex: '0',
    },
  };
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
            v-for="{ ariaLabel, bar, interactive, trackComponent, trackProps } in barEntries"
            :key="bar.key"
            :open-delay="100"
            class="relative z-10 flex-1 min-w-7 flex justify-center"
            :data-testid="`pnl-chart-bar-${bar.key}`"
          >
            <template #activator>
              <component
                :is="trackComponent"
                v-bind="trackProps"
                :aria-label="ariaLabel"
                class="h-36 w-6 sm:w-7 grid grid-rows-2 justify-items-center rounded focus-visible:outline-2 focus-visible:outline-rui-primary"
                :class="interactive ? 'cursor-pointer' : 'cursor-default'"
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
              </component>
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
