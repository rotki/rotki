<script setup lang="ts">
import type { PnlTotals } from '@/modules/history/pnl/types';
import { RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';

const {
  openDataIssuesTotal = 0,
  profitCurrency,
  taxfreeAfterPeriod,
  totals,
} = defineProps<{
  openDataIssuesTotal?: number;
  profitCurrency: string;
  taxfreeAfterPeriod: number | null;
  totals: PnlTotals;
}>();

const SEPARATOR = '·';

const { t } = useI18n({ useScope: 'global' });

const hasFees = computed<boolean>(() => !totals.feesTaxablePnl.isZero());

const taxfreeDays = computed<number | null>(() => {
  if (!taxfreeAfterPeriod || taxfreeAfterPeriod <= 0)
    return null;
  return Math.round(taxfreeAfterPeriod / SECONDS_PER_DAY);
});

const allPriced = computed<boolean>(() => totals.numUnpricedEvents === 0);

const hasOpenIssues = computed<boolean>(() => openDataIssuesTotal > 0);
</script>

<template>
  <div
    class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4"
    data-testid="pnl-kpi-cards"
  >
    <div
      class="flex flex-col justify-between gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-kpi-taxable"
    >
      <div class="text-xs font-medium text-rui-text-secondary">
        {{ t('history.pnl.kpi.taxable_pnl') }}
      </div>
      <FiatDisplay
        :value="totals.taxablePnl"
        :currency="profitCurrency"
        pnl
        class="text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-taxable-value"
      />
      <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span class="inline-flex items-center gap-1">
          {{ t('history.pnl.kpi.disposals_short') }}
          <FiatDisplay
            :value="totals.disposalsTaxablePnl"
            :currency="profitCurrency"
            pnl
          />
        </span>
        <span aria-hidden="true">{{ SEPARATOR }}</span>
        <span class="inline-flex items-center gap-1">
          {{ t('history.pnl.kpi.income_short') }}
          <FiatDisplay
            :value="totals.incomeTaxablePnl"
            :currency="profitCurrency"
            pnl
          />
        </span>
        <template v-if="hasFees">
          <span aria-hidden="true">{{ SEPARATOR }}</span>
          <span
            class="inline-flex items-center gap-1"
            data-testid="pnl-kpi-fees-subtext"
          >
            {{ t('history.pnl.kpi.fees_short') }}
            <FiatDisplay
              :value="totals.feesTaxablePnl"
              :currency="profitCurrency"
              pnl
            />
          </span>
        </template>
      </div>
    </div>

    <div
      class="flex flex-col justify-between gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-kpi-taxfree"
    >
      <div class="flex items-center justify-between gap-2 text-xs font-medium text-rui-text-secondary">
        <span>{{ t('history.pnl.kpi.taxfree_pnl') }}</span>
        <RuiIcon
          name="lu-leaf"
          size="16"
          color="success"
        />
      </div>
      <FiatDisplay
        :value="totals.taxfreePnl"
        :currency="profitCurrency"
        pnl
        class="text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-taxfree-value"
      />
      <div
        class="text-xs text-rui-text-secondary tabular-nums"
        data-testid="pnl-kpi-taxfree-subtext"
      >
        <template v-if="taxfreeDays !== null">
          {{ t('history.pnl.kpi.taxfree_threshold', { count: totals.taxfreeLotsCount, days: taxfreeDays }, totals.taxfreeLotsCount) }}
        </template>
        <template v-else>
          {{ t('history.pnl.kpi.taxfree_disabled') }}
        </template>
      </div>
    </div>

    <div
      class="flex flex-col justify-between gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-kpi-total"
    >
      <div class="text-xs font-medium text-rui-text-secondary">
        {{ t('history.pnl.kpi.total_pnl') }}
      </div>
      <FiatDisplay
        :value="totals.totalPnl"
        :currency="profitCurrency"
        pnl
        class="text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-total-value"
      />
      <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span class="inline-flex items-center gap-1">
          {{ t('history.pnl.kpi.proceeds_short') }}
          <FiatDisplay
            :value="totals.proceeds"
            :currency="profitCurrency"
          />
        </span>
        <span aria-hidden="true">{{ SEPARATOR }}</span>
        <span class="inline-flex items-center gap-1">
          {{ t('history.pnl.kpi.cost_basis_short') }}
          <FiatDisplay
            :value="totals.basisRemoved"
            :currency="profitCurrency"
          />
        </span>
      </div>
    </div>

    <div
      class="flex flex-col justify-between gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
      data-testid="pnl-kpi-events"
    >
      <div class="text-xs font-medium text-rui-text-secondary">
        {{ t('history.pnl.kpi.events_health') }}
      </div>
      <div
        class="text-h5 font-semibold tabular-nums text-rui-text"
        data-testid="pnl-kpi-events-value"
      >
        {{ totals.numEvents }}
      </div>
      <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span>
          {{ t('history.pnl.kpi.lots_consumed', { count: totals.lotsConsumedCount }, totals.lotsConsumedCount) }}
        </span>
        <span aria-hidden="true">{{ SEPARATOR }}</span>
        <span
          v-if="allPriced"
          class="text-rui-success font-medium"
          data-testid="pnl-kpi-priced-ok"
        >
          {{ t('history.pnl.kpi.all_priced') }}
        </span>
        <span
          v-else
          class="text-rui-warning font-medium"
          data-testid="pnl-kpi-unpriced-count"
        >
          {{ t('history.pnl.kpi.unpriced_count', { count: totals.numUnpricedEvents }, totals.numUnpricedEvents) }}
        </span>
        <template v-if="hasOpenIssues">
          <span aria-hidden="true">{{ SEPARATOR }}</span>
          <span
            class="text-rui-warning font-medium"
            data-testid="pnl-kpi-open-issues"
          >
            {{ t('history.pnl.kpi.open_issues_count', { count: openDataIssuesTotal }, openDataIssuesTotal) }}
          </span>
        </template>
      </div>
    </div>
  </div>
</template>
