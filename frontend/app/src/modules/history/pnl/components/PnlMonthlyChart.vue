<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { type BigNumber, Zero } from '@rotki/common';
import { RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { createReusableTemplate, useElementSize } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { computed, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAmountDisplaySettings } from '@/modules/assets/amount-display';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { buildBreakdownInspectRoute, PnlBreakdownTab } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import {
  buildPnlChartBars,
  chartLabelStep,
  formatFiatText,
  MIN_BAR_SLOT_PX,
  type PnlChartBar,
  type PnlChartData,
} from '@/modules/history/pnl/pnl-chart';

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

interface YAxisScale {
  bottom: string | null;
  mode: 'all-zero' | 'mixed' | 'negative' | 'positive';
  top: string | null;
  zeroAtPercent: number | null;
  zeroLabel: string;
}

const {
  byMonth,
  filter,
  fromTimestamp,
  profitCurrency,
  shouldShowAmount,
  toTimestamp,
} = defineProps<{
  byMonth: PnlBreakdownRow[];
  filter?: PnlSummaryFilter;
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
const MIN_ZERO_LABEL_MARGIN_PERCENT = 20;
const AXIS_ABBREVIATION_THRESHOLD = 1000;

const [DefineBarTooltip, ReuseBarTooltip] = createReusableTemplate<{ bar: PnlChartBar }>();
const [DefineBarTrack, ReuseBarTrack] = createReusableTemplate<{ entry: ChartBarEntry }>();

const { locale, t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const {
  abbreviateNumber,
  currencyLocation,
  decimalSeparator,
  floatingPrecision,
  minimumDigitToBeAbbreviated,
  subscriptDecimals,
  thousandSeparator,
  valueRoundingMode,
} = useAmountDisplaySettings();
const { currencies } = useCurrencies();

const currencySymbol = computed<string>(
  () => get(currencies).find(currency => currency.tickerSymbol === profitCurrency)?.unicodeSymbol ?? profitCurrency,
);

const chartData = computed<PnlChartData>(() => buildPnlChartBars(byMonth, get(locale)));

const plot = useTemplateRef<HTMLElement>('plot');
const { width: plotWidth } = useElementSize(plot);

const plotMinWidth = computed<string>(() => `${get(chartData).bars.length * MIN_BAR_SLOT_PX}px`);

const labelStep = computed<number>(() => chartLabelStep(get(chartData).bars.length, get(plotWidth)));

function barLabel(index: number, bar: PnlChartBar): string {
  return index % get(labelStep) === 0 ? bar.shortLabel : '';
}

/** A label that fits its slot sits under its bar; once labels are thinned out, the outer two stay inside the plot. */
function labelAlignClass(index: number): string {
  if (get(labelStep) === 1)
    return 'justify-center';
  if (index === 0)
    return 'justify-start';
  if (index === get(chartData).bars.length - 1)
    return 'justify-end';
  return 'justify-center';
}

const barTrackStyle = computed<{ gridTemplateRows: string }>(() => {
  const { positiveSharePercent } = get(chartData);
  const negativeSharePercent = Number((100 - positiveSharePercent).toFixed(2));
  return {
    gridTemplateRows: `${positiveSharePercent}% ${negativeSharePercent}%`,
  };
});

const zeroBaselineClass = computed<string>(() => {
  const { positiveSharePercent } = get(chartData);
  if (positiveSharePercent === 100)
    return 'bottom-0';
  if (positiveSharePercent === 0)
    return 'top-0';
  return '-translate-y-1/2';
});

const zeroBaselineStyle = computed<{ top?: string }>(() => {
  const { positiveSharePercent } = get(chartData);
  if (positiveSharePercent === 0 || positiveSharePercent === 100)
    return {};
  return { top: `${positiveSharePercent}%` };
});

function formatAriaAmount(value: BigNumber): string {
  const shouldAbbreviate = get(abbreviateNumber)
    && value.abs().gte(10 ** (get(minimumDigitToBeAbbreviated) - 1));
  return formatFiatText(value, {
    abbreviate: shouldAbbreviate,
    currencyLocation: get(currencyLocation),
    currencySymbol: get(currencySymbol),
    decimalSeparator: get(decimalSeparator),
    includePlus: true,
    precision: get(floatingPrecision),
    roundingMode: get(subscriptDecimals) ? undefined : get(valueRoundingMode),
    thousandSeparator: get(thousandSeparator),
  });
}

/**
 * All ticks share one precision so zero and the extremes read alike: one decimal once the
 * largest tick is abbreviated, the user's floating precision otherwise.
 */
function axisPrecision(maxPositive: BigNumber, minNegative: BigNumber): number {
  const abbreviated = maxPositive.gte(AXIS_ABBREVIATION_THRESHOLD)
    || minNegative.abs().gte(AXIS_ABBREVIATION_THRESHOLD);
  return abbreviated ? Math.min(1, get(floatingPrecision)) : get(floatingPrecision);
}

function formatTick(value: BigNumber, precision: number): string {
  return formatFiatText(value, {
    abbreviate: value.abs().gte(AXIS_ABBREVIATION_THRESHOLD),
    currencyLocation: get(currencyLocation),
    currencySymbol: get(currencySymbol),
    decimalSeparator: get(decimalSeparator),
    precision,
    roundingMode: get(subscriptDecimals) ? undefined : get(valueRoundingMode),
    thousandSeparator: get(thousandSeparator),
  });
}

const yAxisScale = computed<YAxisScale>(() => {
  const { maxPositive, minNegative, positiveSharePercent } = get(chartData);
  const precision = axisPrecision(maxPositive, minNegative);
  const formatAxisTick = (value: BigNumber): string => formatTick(value, precision);
  const zeroLabel = formatAxisTick(Zero);
  const hasPositive = maxPositive.isGreaterThan(0);
  const hasNegative = minNegative.isLessThan(0);

  if (!hasPositive && !hasNegative) {
    return {
      bottom: null,
      mode: 'all-zero',
      top: null,
      zeroAtPercent: null,
      zeroLabel,
    };
  }
  if (hasPositive && !hasNegative) {
    return {
      bottom: zeroLabel,
      mode: 'positive',
      top: formatAxisTick(maxPositive),
      zeroAtPercent: null,
      zeroLabel,
    };
  }
  if (!hasPositive && hasNegative) {
    return {
      bottom: formatAxisTick(minNegative),
      mode: 'negative',
      top: zeroLabel,
      zeroAtPercent: null,
      zeroLabel,
    };
  }

  const showMiddleZero = positiveSharePercent >= MIN_ZERO_LABEL_MARGIN_PERCENT
    && positiveSharePercent <= 100 - MIN_ZERO_LABEL_MARGIN_PERCENT;
  return {
    bottom: formatAxisTick(minNegative),
    mode: 'mixed',
    top: formatAxisTick(maxPositive),
    zeroAtPercent: showMiddleZero ? positiveSharePercent : null,
    zeroLabel,
  };
});

const barEntries = computed<ChartBarEntry[]>(() => {
  if (!shouldShowAmount)
    return [];
  const { bars, groupedByYear } = get(chartData);
  return bars.map(bar => buildBarEntry(bar, groupedByYear));
});

function barAriaLabel(bar: PnlChartBar): string {
  return t('history.pnl.insights.bar_aria_label', {
    amount: formatAriaAmount(bar.totalPnl),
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
          ...filter,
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
    <!-- The bubble is dark in both themes, where themed gain and loss colors fall below readable contrast. -->
    <DefineBarTooltip #default="{ bar }">
      <div class="flex flex-col gap-1 text-xs tabular-nums">
        <div class="font-semibold">
          {{ bar.label }}
        </div>
        <div class="flex items-center justify-between gap-3">
          <span>{{ t('history.pnl.insights.tooltip_taxable') }}</span>
          <FiatDisplay
            :value="bar.realizedPnl"
            :currency="profitCurrency"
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
          />
        </div>
        <div
          v-if="!bar.taxfreePnl.isZero()"
          class="flex items-center justify-between gap-3 border-t border-white/20 pt-1 font-medium"
          data-testid="pnl-chart-tooltip-total"
        >
          <span>{{ t('history.pnl.insights.tooltip_total') }}</span>
          <FiatDisplay
            :value="bar.totalPnl"
            :currency="profitCurrency"
          />
        </div>
        <div class="text-white/80">
          {{ t('history.pnl.insights.tooltip_events', { count: formatCount(bar.numEvents) }, bar.numEvents) }}
        </div>
      </div>
    </DefineBarTooltip>

    <DefineBarTrack #default="{ entry }">
      <component
        :is="entry.trackComponent"
        v-bind="entry.trackProps"
        :aria-label="entry.ariaLabel"
        class="h-36 w-full max-w-7 grid justify-items-center rounded focus-visible:outline-2 focus-visible:outline-rui-primary"
        :class="entry.interactive ? 'cursor-pointer' : 'cursor-default'"
        :style="barTrackStyle"
        data-testid="pnl-chart-bar-track"
      >
        <div
          v-if="entry.bar.isPositive && entry.bar.heightPercent > 0"
          class="row-start-1 self-end w-full rounded-t bg-rui-success/80 transition-all"
          :style="{ height: `${entry.bar.heightPercent}%` }"
          data-testid="pnl-bar-positive"
        />
        <div
          v-if="!entry.bar.isPositive && entry.bar.heightPercent > 0"
          class="row-start-2 self-start w-full rounded-b bg-rui-error/80 transition-all"
          :style="{ height: `${entry.bar.heightPercent}%` }"
          data-testid="pnl-bar-negative"
        />
      </component>
    </DefineBarTrack>
    <div class="flex flex-wrap items-baseline justify-between gap-x-2">
      <h2 class="text-base font-semibold text-rui-text">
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
      class="mt-2 flex items-start gap-2"
      data-testid="pnl-chart-bars"
    >
      <div
        class="relative h-36 shrink-0 flex flex-col text-right text-[11px] leading-none text-rui-text-secondary tabular-nums select-none"
        :class="yAxisScale.mode === 'all-zero' ? 'justify-center' : 'justify-between'"
        aria-hidden="true"
        data-testid="pnl-chart-y-axis"
      >
        <span
          v-if="yAxisScale.mode === 'all-zero'"
          data-testid="pnl-chart-y-zero"
        >
          {{ yAxisScale.zeroLabel }}
        </span>
        <template v-else>
          <span
            v-if="yAxisScale.top !== null"
            data-testid="pnl-chart-y-top"
          >
            {{ yAxisScale.top }}
          </span>
          <span
            v-if="yAxisScale.zeroAtPercent !== null"
            class="absolute right-0 -translate-y-1/2"
            :style="{ top: `${yAxisScale.zeroAtPercent}%` }"
            data-testid="pnl-chart-y-zero"
          >
            {{ yAxisScale.zeroLabel }}
          </span>
          <span
            v-if="yAxisScale.bottom !== null"
            data-testid="pnl-chart-y-bottom"
          >
            {{ yAxisScale.bottom }}
          </span>
        </template>
      </div>

      <div
        ref="plot"
        class="min-w-0 flex-1 overflow-x-auto"
      >
        <div
          class="flex flex-col gap-1.5 w-full"
          :style="{ minWidth: plotMinWidth }"
          data-testid="pnl-chart-scroll-content"
        >
          <div class="relative flex items-center gap-1.5">
            <div
              class="pointer-events-none absolute inset-x-0 h-px bg-rui-divider"
              :class="zeroBaselineClass"
              :style="zeroBaselineStyle"
              aria-hidden="true"
              data-testid="pnl-chart-zero-baseline"
            />
            <RuiTooltip
              v-for="entry in barEntries"
              :key="entry.bar.key"
              :open-delay="100"
              class="relative z-10 flex-1 min-w-3 flex justify-center"
              :data-testid="`pnl-chart-bar-${entry.bar.key}`"
            >
              <template #activator>
                <ReuseBarTrack :entry="entry" />
              </template>
              <ReuseBarTooltip :bar="entry.bar" />
            </RuiTooltip>
          </div>
          <div class="flex items-start gap-1.5">
            <span
              v-for="(bar, index) in chartData.bars"
              :key="bar.key"
              class="flex flex-1 min-w-3 whitespace-nowrap text-xs text-rui-text-secondary"
              :class="labelAlignClass(index)"
              data-testid="pnl-chart-bar-label"
            >
              {{ barLabel(index, bar) }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
