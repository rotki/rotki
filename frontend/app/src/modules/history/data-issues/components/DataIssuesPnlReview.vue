<script setup lang="ts">
import type { PnlIssueReview } from '@/modules/history/data-issues/use-data-issues-page-list';
import type { DataIssuesPnlScope } from '@/modules/history/data-issues/use-data-issues-pnl-scope';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { type LocationQueryRaw, useRouter } from 'vue-router';
import { PnlEventFilters, pnlFilterQuery } from '@/modules/history/pnl/pnl-filters';
import { ALL_TIME_YEAR, CUSTOM_YEAR, getQuarterUtcBounds, serializePeriodQuery } from '@/modules/history/pnl/pnl-period';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';
import { Quarter } from '@/modules/settings/types/frontend-settings';

const { review } = defineProps<{
  review: PnlIssueReview;
}>();

const emit = defineEmits<{
  clear: [];
}>();

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();
const { getReturnQuery } = usePnlReviewStore();

/** Reconstruct the period when the user opened a saved link without first visiting the report. */
function periodQuery({ fromTimestamp, toTimestamp }: DataIssuesPnlScope): LocationQueryRaw {
  if (fromTimestamp === undefined && toTimestamp === undefined)
    return { year: ALL_TIME_YEAR };

  if (fromTimestamp !== undefined && toTimestamp !== undefined) {
    const year = new Date(fromTimestamp * 1000).getUTCFullYear();
    for (const quarter of Object.values(Quarter)) {
      const bounds = getQuarterUtcBounds(year, quarter);
      if (bounds.fromTimestamp === fromTimestamp && bounds.toTimestamp === toTimestamp)
        return serializePeriodQuery({ customEnd: undefined, customStart: undefined, quarter, year: String(year) });
    }
  }
  return serializePeriodQuery({ customEnd: toTimestamp, customStart: fromTimestamp, quarter: Quarter.ALL, year: CUSTOM_YEAR });
}

const reportFilters = computed<PnlEventFilters | undefined>(() => {
  const { eventFilters } = review.scope;
  if (!eventFilters)
    return {};
  try {
    return PnlEventFilters.strict().safeParse(JSON.parse(eventFilters)).data;
  }
  catch {
    // The failed issue request already reports the malformed link. Never widen its scope.
    return undefined;
  }
});

async function backToReport(): Promise<void> {
  const { fromTimestamp, toTimestamp } = review.scope;
  const events = get(reportFilters);
  if (!events)
    return;
  const query = getReturnQuery({ ...events, fromTimestamp, toTimestamp }) ?? { ...periodQuery(review.scope), ...pnlFilterQuery(events) };
  await router.push({ name: '/history/pnl/', query });
}
</script>

<template>
  <section
    data-testid="data-issues-pnl-scope-banner"
    class="flex flex-wrap justify-between items-start gap-3 p-4 border border-default rounded-rui-card bg-rui-surface"
  >
    <div class="flex flex-col gap-1 flex-1 min-w-64">
      <div class="text-caption text-rui-text-secondary">
        {{ review.rangeLabel ? t('data_issues.pnl_scope.description_range', { range: review.rangeLabel }) : t('data_issues.pnl_scope.description_all_time') }}
        <span
          v-if="review.scope.eventFilters"
          class="ml-2 font-medium"
        >
          {{ t('data_issues.pnl_scope.filtered') }}
        </span>
      </div>
      <div
        class="flex flex-col gap-1 tabular-nums"
        aria-live="polite"
        :aria-busy="review.loading"
      >
        <h2
          class="text-h6"
          data-testid="data-issues-matching-count"
        >
          <template v-if="review.matches === undefined">
            {{ t('data_issues.pnl_scope.title') }}
          </template>
          <template v-else-if="review.costBasisGroups !== undefined">
            {{ t('data_issues.pnl_scope.cost_basis', { count: review.matches }, review.matches) }}
            {{ t('data_issues.pnl_scope.cost_basis_across', { count: review.costBasisGroups }, review.costBasisGroups) }}
          </template>
          <template v-else-if="review.pricesOnly">
            {{ t('data_issues.pnl_scope.prices', { count: review.matches }, review.matches) }}
          </template>
          <template v-else>
            {{ t('data_issues.pnl_scope.issues', { count: review.matches }, review.matches) }}
          </template>
        </h2>
        <span v-if="review.costBasisGroups !== undefined && review.matches !== undefined && review.matches > review.costBasisGroups">
          {{ t('data_issues.pnl_scope.cost_basis_relationship') }}
        </span>
        <div
          v-if="review.pricesOnly"
          class="text-body-2"
        >
          <span v-if="review.unpricedEvents !== undefined">
            {{ t('data_issues.pnl_scope.unpriced', { count: review.unpricedEvents }, review.unpricedEvents) }}
          </span>
          {{ t('data_issues.pnl_scope.relationship') }}
        </div>
        <div
          v-if="review.profileOpen !== undefined"
          class="text-caption text-rui-text-secondary"
        >
          {{ t('data_issues.pnl_scope.profile_open', { count: review.profileOpen }, review.profileOpen) }}
        </div>
      </div>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <RuiButton
        color="primary"
        variant="outlined"
        size="sm"
        :disabled="!reportFilters"
        data-testid="data-issues-back-to-report"
        @click="backToReport()"
      >
        <template #prepend>
          <RuiIcon
            name="lu-arrow-left"
            size="16"
          />
        </template>
        {{ t('data_issues.pnl_scope.return') }}
      </RuiButton>
      <RuiButton
        size="sm"
        variant="text"
        data-testid="data-issues-clear-pnl-scope"
        @click="emit('clear')"
      >
        {{ t('data_issues.pnl_scope.clear') }}
      </RuiButton>
    </div>
  </section>
</template>
