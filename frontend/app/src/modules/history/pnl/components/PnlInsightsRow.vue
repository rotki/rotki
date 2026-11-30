<script setup lang="ts">
import type { PnlBreakdownRow, PnlInsights, PnlTotals } from '@/modules/history/pnl/types';
import { RuiChip, RuiTooltip } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import {
  buildPnlChartBars,
  computeTaxableSplit,
  type PnlChartData,
  type TaxableSplit,
} from '@/modules/history/pnl/pnl-chart';

const {
  byMonth,
  insights,
  profitCurrency,
  totals,
} = defineProps<{
  byMonth: PnlBreakdownRow[];
  insights: PnlInsights;
  profitCurrency: string;
  totals: PnlTotals;
}>();

const EMPTY_PLACEHOLDER = '-';

const { t } = useI18n({ useScope: 'global' });
const { getAssetInfo } = useAssetInfoRetrieval();

const chartData = computed<PnlChartData>(() => buildPnlChartBars(byMonth));
const taxableSplit = computed<TaxableSplit | null>(() => computeTaxableSplit(totals.taxablePnl, totals.taxfreePnl));

function resolveAssetSymbol(assetId: string): string {
  return getAssetInfo(assetId)?.symbol || assetId;
}

const topGainerSymbol = computed<string | null>(() =>
  insights.topGainer ? resolveAssetSymbol(insights.topGainer.asset) : null);

const largestLossSymbol = computed<string | null>(() =>
  insights.largestLoss ? resolveAssetSymbol(insights.largestLoss.asset) : null);
</script>

<template>
  <div
    class="grid grid-cols-1 lg:grid-cols-3 gap-4"
    data-testid="pnl-insights-row"
  >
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
        v-else
        class="relative mt-2 flex items-start gap-1.5 overflow-x-auto"
        data-testid="pnl-chart-bars"
      >
        <div
          class="pointer-events-none absolute inset-x-0 top-18 h-px bg-rui-divider"
          aria-hidden="true"
          data-testid="pnl-chart-zero-baseline"
        />
        <div
          v-for="bar in chartData.bars"
          :key="bar.key"
          class="relative z-10 flex-1 min-w-7 flex flex-col items-center gap-1.5"
          :data-testid="`pnl-chart-bar-${bar.key}`"
        >
          <RuiTooltip :open-delay="100">
            <template #activator>
              <div
                class="h-36 w-6 sm:w-7 grid grid-rows-2 justify-items-center cursor-default"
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
              >
                <span>{{ t('history.pnl.insights.tooltip_taxfree') }}</span>
                <FiatDisplay
                  :value="bar.taxfreePnl"
                  :currency="profitCurrency"
                  pnl
                />
              </div>
              <div class="text-rui-text-secondary">
                {{ t('history.pnl.insights.tooltip_events', { count: bar.numEvents }, bar.numEvents) }}
              </div>
            </div>
          </RuiTooltip>
          <span class="text-xs text-rui-text-secondary truncate max-w-full">
            {{ bar.shortLabel }}
          </span>
        </div>
      </div>
    </section>

    <section
      class="flex flex-col gap-4 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-key-insights"
    >
      <h2 class="text-sm font-semibold text-rui-text">
        {{ t('history.pnl.insights.title') }}
      </h2>

      <dl class="flex flex-col gap-3 text-sm">
        <div
          class="flex items-center justify-between gap-2"
          data-testid="pnl-insight-top-gainer"
        >
          <dt class="text-rui-text-secondary">
            {{ t('history.pnl.insights.top_gainer') }}
          </dt>
          <dd class="flex items-center gap-2 font-medium tabular-nums">
            <template v-if="insights.topGainer && topGainerSymbol">
              <RuiChip
                size="xs"
                color="success"
                variant="tonal"
              >
                {{ topGainerSymbol }}
              </RuiChip>
              <FiatDisplay
                :value="insights.topGainer.totalPnl"
                :currency="profitCurrency"
                pnl
              />
            </template>
            <span
              v-else
              class="text-rui-text-secondary"
            >
              {{ EMPTY_PLACEHOLDER }}
            </span>
          </dd>
        </div>

        <div
          class="flex items-center justify-between gap-2"
          data-testid="pnl-insight-largest-loss"
        >
          <dt class="text-rui-text-secondary">
            {{ t('history.pnl.insights.largest_loss') }}
          </dt>
          <dd class="flex items-center gap-2 font-medium tabular-nums">
            <template v-if="insights.largestLoss && largestLossSymbol">
              <RuiChip
                size="xs"
                color="error"
                variant="tonal"
              >
                {{ largestLossSymbol }}
              </RuiChip>
              <FiatDisplay
                :value="insights.largestLoss.totalPnl"
                :currency="profitCurrency"
                pnl
              />
            </template>
            <span
              v-else
              class="text-rui-text-secondary"
            >
              {{ EMPTY_PLACEHOLDER }}
            </span>
          </dd>
        </div>

        <div
          class="flex items-center justify-between gap-2"
          data-testid="pnl-insight-deductible-fees"
        >
          <dt class="text-rui-text-secondary">
            {{ t('history.pnl.insights.deductible_fees') }}
          </dt>
          <dd class="font-medium tabular-nums">
            <FiatDisplay
              :value="insights.deductibleFees"
              :currency="profitCurrency"
              pnl
            />
          </dd>
        </div>
      </dl>

      <div
        v-if="taxableSplit"
        class="flex flex-col gap-1.5 pt-3 border-t border-rui-divider"
        data-testid="pnl-insight-tax-split"
      >
        <div class="flex items-center justify-between text-xs text-rui-text-secondary tabular-nums">
          <span>{{ t('history.pnl.insights.taxable_split_label', { percent: taxableSplit.taxablePercent }) }}</span>
          <span>{{ t('history.pnl.insights.taxfree_split_label', { percent: taxableSplit.taxfreePercent }) }}</span>
        </div>
        <div class="flex h-2 w-full overflow-hidden rounded-full bg-rui-surface-container">
          <div
            class="h-full bg-rui-primary"
            :style="{ width: `${taxableSplit.taxablePercent}%` }"
          />
          <div
            class="h-full bg-rui-success"
            :style="{ width: `${taxableSplit.taxfreePercent}%` }"
          />
        </div>
      </div>
    </section>
  </div>
</template>
