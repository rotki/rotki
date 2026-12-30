<script setup lang="ts">
import type { PnlHealth, PnlTotals } from '@/modules/history/pnl/types';
import { RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';
import { IssueKind } from '@/modules/history/data-issues/constants';
import PnlPartialChip from '@/modules/history/pnl/components/PnlPartialChip.vue';

const {
  openDataIssues,
  partial = false,
  profitCurrency,
  taxfreeAfterPeriod,
  totals,
} = defineProps<{
  openDataIssues?: PnlHealth['openDataIssues'];
  /** Whether the totals cover only the events processed so far. */
  partial?: boolean;
  profitCurrency: string;
  taxfreeAfterPeriod: number | null;
  totals: PnlTotals;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const hasFees = computed<boolean>(() => !totals.feesTaxablePnl.isZero());

const taxfreeDays = computed<number | null>(() => {
  if (!taxfreeAfterPeriod || taxfreeAfterPeriod <= 0)
    return null;
  return Math.round(taxfreeAfterPeriod / SECONDS_PER_DAY);
});

const openDataIssuesTotal = computed<number>(() => openDataIssues?.total ?? 0);

const missingCostBasisCount = computed<number>(() => openDataIssues?.byKind[IssueKind.MISSING_COST_BASIS] ?? 0);

const hasUnpricedEvents = computed<boolean>(() => totals.numUnpricedEvents > 0);

const hasMissingCostBasis = computed<boolean>(() => get(missingCostBasisCount) > 0);

const allPricedAndComplete = computed<boolean>(() => !get(hasUnpricedEvents) && !get(hasMissingCostBasis));

const showOpenIssuesTotal = computed<boolean>(() => get(openDataIssuesTotal) > get(missingCostBasisCount));
</script>

<template>
  <div
    class="grid grid-cols-2 xl:grid-cols-4 gap-3 sm:gap-4"
    data-testid="pnl-kpi-cards"
  >
    <div
      class="grid min-w-0 grid-cols-1 row-span-3 grid-rows-subgrid items-start gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-3 sm:p-4"
      data-testid="pnl-kpi-taxable"
    >
      <div class="flex items-center justify-between gap-2 text-xs font-medium text-rui-text-secondary">
        <span>{{ t('history.pnl.kpi.taxable_pnl') }}</span>
        <PnlPartialChip v-if="partial" />
      </div>
      <FiatDisplay
        :value="totals.taxablePnl"
        :currency="profitCurrency"
        pnl
        class="text-base sm:text-h6 2xl:text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-taxable-value"
      />
      <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span class="inline-flex max-w-full flex-wrap items-center gap-x-1">
          {{ t('history.pnl.kpi.disposals_short') }}
          <FiatDisplay
            :value="totals.disposalsTaxablePnl"
            :currency="profitCurrency"
            pnl
          />
        </span>
        <span class="inline-flex max-w-full flex-wrap items-center gap-x-1">
          {{ t('history.pnl.kpi.income_short') }}
          <FiatDisplay
            :value="totals.incomeTaxablePnl"
            :currency="profitCurrency"
            pnl
          />
        </span>
        <span
          v-if="hasFees"
          class="inline-flex max-w-full flex-wrap items-center gap-x-1"
          data-testid="pnl-kpi-fees-subtext"
        >
          {{ t('history.pnl.kpi.fees_short') }}
          <FiatDisplay
            :value="totals.feesTaxablePnl"
            :currency="profitCurrency"
            pnl
          />
        </span>
      </div>
    </div>

    <div
      class="grid min-w-0 grid-cols-1 row-span-3 grid-rows-subgrid items-start gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-3 sm:p-4"
      data-testid="pnl-kpi-taxfree"
    >
      <div class="flex items-center justify-between gap-2 text-xs font-medium text-rui-text-secondary">
        <span>{{ t('history.pnl.kpi.taxfree_pnl') }}</span>
        <PnlPartialChip v-if="partial" />
        <RuiIcon
          v-else
          name="lu-leaf"
          size="16"
          color="success"
        />
      </div>
      <FiatDisplay
        :value="totals.taxfreePnl"
        :currency="profitCurrency"
        pnl
        class="text-base sm:text-h6 2xl:text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-taxfree-value"
      />
      <div
        class="flex flex-wrap items-center gap-x-1 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums"
        data-testid="pnl-kpi-taxfree-subtext"
      >
        <template v-if="taxfreeDays !== null">
          <span class="whitespace-nowrap">
            {{ t('history.pnl.kpi.taxfree_threshold', { days: taxfreeDays }) }}
          </span>
          <span class="whitespace-nowrap">
            {{ t('history.pnl.kpi.taxfree_long_term_lots', { count: formatCount(totals.taxfreeLotsCount) }, totals.taxfreeLotsCount) }}
          </span>
        </template>
        <template v-else>
          <span>{{ t('history.pnl.kpi.taxfree_disabled') }}</span>
        </template>
      </div>
    </div>

    <div
      class="grid min-w-0 grid-cols-1 row-span-3 grid-rows-subgrid items-start gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-3 sm:p-4"
      data-testid="pnl-kpi-total"
    >
      <div class="flex items-center justify-between gap-2 text-xs font-medium text-rui-text-secondary">
        <span>{{ t('history.pnl.kpi.total_pnl') }}</span>
        <PnlPartialChip v-if="partial" />
      </div>
      <FiatDisplay
        :value="totals.totalPnl"
        :currency="profitCurrency"
        pnl
        class="text-base sm:text-h6 2xl:text-h5 font-semibold tabular-nums"
        data-testid="pnl-kpi-total-value"
      />
      <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span class="inline-flex max-w-full flex-wrap items-center gap-x-1">
          {{ t('history.pnl.kpi.proceeds_short') }}
          <FiatDisplay
            :value="totals.proceeds"
            :currency="profitCurrency"
          />
        </span>
        <span class="inline-flex max-w-full flex-wrap items-center gap-x-1">
          {{ t('history.pnl.kpi.cost_basis_short') }}
          <FiatDisplay
            :value="totals.basisRemoved"
            :currency="profitCurrency"
          />
        </span>
        <span
          v-if="totals.superficialLoss?.gt(0)"
          class="inline-flex max-w-full flex-wrap items-center gap-x-1"
          data-testid="pnl-kpi-superficial-loss"
        >
          {{ t('cost_basis_overlay.superficial_loss') }}
          <FiatDisplay
            :value="totals.superficialLoss"
            :currency="profitCurrency"
          />
        </span>
      </div>
    </div>

    <div
      class="grid min-w-0 grid-cols-1 row-span-3 grid-rows-subgrid items-start gap-2 rounded-rui-card border border-rui-divider bg-rui-surface p-3 sm:p-4"
      data-testid="pnl-kpi-events"
    >
      <div class="flex items-center justify-between gap-2 text-xs font-medium text-rui-text-secondary">
        <span>{{ t('history.pnl.kpi.events_health') }}</span>
        <PnlPartialChip v-if="partial" />
      </div>
      <div
        class="text-base sm:text-h6 2xl:text-h5 font-semibold tabular-nums text-rui-text"
        data-testid="pnl-kpi-events-value"
      >
        {{ formatCount(totals.numEvents) }}
      </div>
      <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-rui-text-secondary tabular-nums">
        <span class="whitespace-nowrap">
          {{ t('history.pnl.kpi.lots_consumed', { count: formatCount(totals.lotsConsumedCount) }, totals.lotsConsumedCount) }}
        </span>
        <span
          v-if="allPricedAndComplete"
          class="text-rui-success font-medium whitespace-nowrap"
          data-testid="pnl-kpi-priced-ok"
        >
          {{ t('history.pnl.kpi.all_priced') }}
        </span>
        <span
          v-if="hasUnpricedEvents"
          class="text-rui-warning font-medium whitespace-nowrap"
          data-testid="pnl-kpi-unpriced-count"
        >
          {{ t('history.pnl.kpi.unpriced_count', { count: formatCount(totals.numUnpricedEvents) }, totals.numUnpricedEvents) }}
        </span>
        <span
          v-if="hasMissingCostBasis"
          class="text-rui-warning font-medium whitespace-nowrap"
          data-testid="pnl-kpi-missing-basis-count"
        >
          {{ t('history.pnl.kpi.missing_basis_count', { count: formatCount(missingCostBasisCount) }, missingCostBasisCount) }}
        </span>
        <span
          v-if="showOpenIssuesTotal"
          class="text-rui-warning font-medium whitespace-nowrap"
          data-testid="pnl-kpi-open-issues"
        >
          {{ t('history.pnl.kpi.open_issues_count', { count: formatCount(openDataIssuesTotal) }, openDataIssuesTotal) }}
        </span>
      </div>
    </div>
  </div>
</template>
