<script setup lang="ts">
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';

const { filter, pending, summary } = defineProps<{
  filter: PnlSummaryFilter;
  pending: boolean;
  summary: PnlReportSummary;
}>();

const { t } = useI18n({ useScope: 'global' });
const heading = useTemplateRef<HTMLHeadingElement>('heading');
const store = usePnlReviewStore();
const { review } = storeToRefs(store);

const comparable = computed<boolean>(() => {
  const before = get(review);
  return before?.currency === summary.profitCurrency && before.method === summary.method;
});

const priceIssues = computed<number>(() => summary.health.openDataIssues.byKind.missing_price ?? 0);

const showOpenIssues = computed<boolean>(() => {
  const before = get(review);
  if (!before)
    return false;
  const beforeOther = before.openIssues - before.priceIssues;
  const afterOther = summary.health.openDataIssues.total - get(priceIssues);
  return (!before.ruleSaved && (beforeOther > 0 || afterOther > 0 || (!before.priceIssues && !get(priceIssues))))
    || beforeOther !== afterOther;
});

watch(review, (next) => {
  if (next?.ruleSaved)
    get(heading)?.focus();
}, { flush: 'post' });
</script>

<template>
  <section
    v-if="review && store.reviewForPeriod(filter)"
    class="flex flex-wrap items-start justify-between gap-3 rounded-rui-card border border-default bg-rui-surface p-4 text-sm"
    data-testid="pnl-review-changes"
  >
    <div
      class="flex min-w-0 flex-col gap-2"
      role="status"
    >
      <h2
        ref="heading"
        tabindex="-1"
        class="font-medium"
      >
        {{ review.ruleSaved ? t('history.pnl.review.rule_saved') : t('history.pnl.review.issues') }}
      </h2>
      <span v-if="!comparable">{{ t('history.pnl.review.incompatible') }}</span>
      <span v-else-if="pending || !summary.rulesAttributionComplete">{{ t('history.pnl.review.pending') }}</span>
      <template v-else>
        <div class="flex flex-wrap gap-x-6 gap-y-2 tabular-nums">
          <span v-if="review.ruleSaved || review.unruled !== summary.unruledEventsCount">
            {{ t('history.pnl.review.unruled', { after: summary.unruledEventsCount, before: review.unruled }) }}
          </span>
          <span v-if="showOpenIssues">
            {{ t('history.pnl.review.open_issues', { after: summary.health.openDataIssues.total, before: review.openIssues }) }}
          </span>
          <span v-if="(!review.ruleSaved && review.priceIssues > 0) || review.unpriced !== summary.totals.numUnpricedEvents">
            {{ t('history.pnl.review.unpriced', { after: summary.totals.numUnpricedEvents, before: review.unpriced }) }}
          </span>
          <span v-if="(!review.ruleSaved && review.priceIssues > 0) || review.priceIssues !== priceIssues">
            {{ t('history.pnl.review.issues_count', { after: priceIssues, before: review.priceIssues }) }}
          </span>
          <span class="flex flex-wrap items-center gap-1">
            {{ t('history.pnl.kpi.total_pnl') }}
            <FiatDisplay
              :value="review.total"
              :currency="review.currency"
            />
            <RuiIcon
              name="lu-arrow-right"
              size="14"
              aria-hidden="true"
            />
            <span class="sr-only">{{ t('history.pnl.review.now') }}</span>
            <FiatDisplay
              :value="summary.totals.totalPnl"
              :currency="review.currency"
            />
          </span>
        </div>
        <div class="text-xs text-rui-text-secondary">
          <span v-if="review.incomplete">{{ t('history.pnl.review.partial') }}</span>
          <span v-else-if="priceIssues < review.priceIssues && summary.totals.numUnpricedEvents === review.unpriced">
            {{ t('history.pnl.review.related') }}
          </span>
          {{ t('history.pnl.review.scope') }}
        </div>
      </template>
    </div>
    <RuiButton
      variant="text"
      size="sm"
      data-testid="pnl-review-dismiss"
      @click="store.dismiss()"
    >
      {{ t('common.actions.dismiss') }}
    </RuiButton>
  </section>
</template>
