<script setup lang="ts">
import type { PnlBreakdownRow, PnlInsights, PnlTotals } from '@/modules/history/pnl/types';
import { type BigNumber, getAddressFromEvmIdentifier, isEvmIdentifier } from '@rotki/common';
import { RuiChip } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAmountDisplaySettings } from '@/modules/assets/amount-display';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { NO_COLLECTION_RESOLVE, useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import AccountingAssistant from '@/modules/history/data-issues/components/AccountingAssistant.vue';
import PnlMonthlyChart from '@/modules/history/pnl/components/PnlMonthlyChart.vue';
import { computeTaxableSplit, type TaxableSplit } from '@/modules/history/pnl/pnl-chart';

interface AssetHighlightLabel {
  symbol: string;
  title: string;
}

interface AssetHighlightRow {
  chipColor: 'error' | 'success';
  label: string;
  symbol: string | null;
  testId: string;
  title: string | null;
  totalPnl: BigNumber | null;
}

const {
  byMonth,
  fromTimestamp,
  insights,
  profitCurrency,
  showAssistant = false,
  toTimestamp,
  totals,
} = defineProps<{
  byMonth: PnlBreakdownRow[];
  fromTimestamp?: number;
  insights: PnlInsights;
  profitCurrency: string;
  showAssistant?: boolean;
  toTimestamp?: number;
  totals: PnlTotals;
}>();

const emit = defineEmits<{
  'select-year': [year: string];
}>();

const EMPTY_PLACEHOLDER = '-';

const { t } = useI18n({ useScope: 'global' });
const { getAssetInfo } = useAssetInfoRetrieval();
const { getChainName } = useSupportedChains();
const { shouldShowAmount } = useAmountDisplaySettings();

const taxableSplit = computed<TaxableSplit | null>(() => computeTaxableSplit(totals.taxablePnl, totals.taxfreePnl));

function resolveAssetSymbol(assetId: string): string {
  return getAssetInfo(assetId, NO_COLLECTION_RESOLVE)?.symbol || assetId;
}

function formatAssetWithChain(assetId: string): string {
  const info = getAssetInfo(assetId, NO_COLLECTION_RESOLVE);
  const symbol = info?.symbol || assetId;
  if (!info?.symbol)
    return symbol;

  if (info.evmChain) {
    const chainName = getChainName(info.evmChain);
    if (chainName)
      return `${symbol} (${chainName})`;
  }

  return assetId;
}

function formatAssetWithContract(assetId: string): string {
  const info = getAssetInfo(assetId, NO_COLLECTION_RESOLVE);
  const symbol = info?.symbol;
  if (!symbol)
    return assetId;

  if (isEvmIdentifier(assetId)) {
    const address = getAddressFromEvmIdentifier(assetId);
    if (address.length > 10)
      return `${symbol} (${address.slice(0, 6)}…${address.slice(-4)})`;
  }

  return assetId;
}

function resolveHighlightLabels(
  topGainerAsset: string | undefined,
  largestLossAsset: string | undefined,
): { largestLoss: AssetHighlightLabel | null; topGainer: AssetHighlightLabel | null } {
  const gainerSymbol = topGainerAsset ? resolveAssetSymbol(topGainerAsset) : null;
  const lossSymbol = largestLossAsset ? resolveAssetSymbol(largestLossAsset) : null;

  if (
    !topGainerAsset
    || !largestLossAsset
    || topGainerAsset === largestLossAsset
    || gainerSymbol !== lossSymbol
  ) {
    return {
      largestLoss: lossSymbol ? { symbol: lossSymbol, title: lossSymbol } : null,
      topGainer: gainerSymbol ? { symbol: gainerSymbol, title: gainerSymbol } : null,
    };
  }

  const gainerWithChain = formatAssetWithChain(topGainerAsset);
  const lossWithChain = formatAssetWithChain(largestLossAsset);
  if (gainerWithChain !== lossWithChain) {
    return {
      largestLoss: { symbol: lossWithChain, title: largestLossAsset },
      topGainer: { symbol: gainerWithChain, title: topGainerAsset },
    };
  }

  return {
    largestLoss: { symbol: formatAssetWithContract(largestLossAsset), title: largestLossAsset },
    topGainer: { symbol: formatAssetWithContract(topGainerAsset), title: topGainerAsset },
  };
}

function buildHighlightRow(
  chipColor: 'error' | 'success',
  label: string,
  testId: string,
  highlight: AssetHighlightLabel | null,
  totalPnl: BigNumber | null,
): AssetHighlightRow {
  return {
    chipColor,
    label,
    symbol: highlight?.symbol ?? null,
    testId,
    title: highlight?.title ?? null,
    totalPnl,
  };
}

const assetHighlights = computed<AssetHighlightRow[]>(() => {
  const labels = resolveHighlightLabels(insights.topGainer?.asset, insights.largestLoss?.asset);
  return [
    buildHighlightRow(
      'success',
      t('history.pnl.insights.top_gainer'),
      'pnl-insight-top-gainer',
      labels.topGainer,
      insights.topGainer?.totalPnl ?? null,
    ),
    buildHighlightRow(
      'error',
      t('history.pnl.insights.largest_loss'),
      'pnl-insight-largest-loss',
      labels.largestLoss,
      insights.largestLoss?.totalPnl ?? null,
    ),
  ];
});
</script>

<template>
  <div
    class="grid grid-cols-1 lg:grid-cols-3 gap-4"
    data-testid="pnl-insights-row"
  >
    <PnlMonthlyChart
      :by-month="byMonth"
      :from-timestamp="fromTimestamp"
      :profit-currency="profitCurrency"
      :should-show-amount="shouldShowAmount"
      :to-timestamp="toTimestamp"
      @select-year="emit('select-year', $event)"
    />

    <section
      class="flex flex-col gap-4 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-key-insights"
    >
      <h2 class="text-base font-semibold text-rui-text">
        {{ t('history.pnl.insights.title') }}
      </h2>

      <dl class="flex flex-col gap-3 text-sm">
        <div
          v-for="row in assetHighlights"
          :key="row.testId"
          class="flex items-center justify-between gap-2"
          :data-testid="row.testId"
        >
          <dt class="shrink-0 text-rui-text-secondary">
            {{ row.label }}
          </dt>
          <dd class="flex min-w-0 items-center gap-2 font-medium tabular-nums">
            <template v-if="row.symbol && row.totalPnl">
              <RuiChip
                size="xs"
                :color="row.chipColor"
                variant="tonal"
                class="max-w-32 min-w-0"
                :class="{ blur: !shouldShowAmount }"
                :title="row.title ?? undefined"
                data-testid="pnl-insight-asset-chip"
              >
                <span class="truncate">{{ row.symbol }}</span>
              </RuiChip>
              <FiatDisplay
                :value="row.totalPnl"
                :currency="profitCurrency"
                pnl
                class="shrink-0"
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
          data-testid="pnl-insight-net-fee-pnl"
        >
          <dt class="text-rui-text-secondary">
            {{ t('history.pnl.insights.net_fee_pnl') }}
          </dt>
          <dd class="font-medium tabular-nums">
            <FiatDisplay
              :value="insights.netFeePnl"
              :currency="profitCurrency"
              pnl
            />
          </dd>
        </div>
      </dl>

      <div
        v-if="taxableSplit && shouldShowAmount"
        class="mt-auto flex flex-col gap-1.5 pt-3 border-t border-rui-divider"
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
  <AccountingAssistant
    v-if="showAssistant"
    :context="{ report: 'drivers', filter: { fromTimestamp, toTimestamp } }"
  />
</template>
