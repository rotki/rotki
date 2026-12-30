<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlHealth, PnlSummaryFilter, PnlUnruledEventGroup } from '@/modules/history/pnl/types';
import { RuiAlert, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { isKnownIssueKind, IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useDataIssuesFormat } from '@/modules/history/data-issues/use-data-issues-format';
import { pnlIssueQuery } from '@/modules/history/data-issues/use-data-issues-pnl-scope';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import PnlUnruledEvents from '@/modules/history/pnl/components/PnlUnruledEvents.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

/**
 * Lists what is missing from the report, one row per problem with its effect on the totals and
 * the place to fix it.
 *
 * @remarks
 * Unpriced events and open missing price issues are counted apart and shown as they are. They
 * overlap without matching: a dismissed issue still leaves its event unpriced, and an issue on an
 * acquisition leaves no event unpriced, so neither count can be derived from the other.
 */
const {
  filter,
  method,
  openDataIssues = { byKind: {}, total: 0 },
  processing = false,
  unpricedEventsCount = 0,
  unruledEventGroups = [],
  unruledEventsCount = 0,
  updating = false,
} = defineProps<{
  filter?: PnlSummaryFilter;
  method?: CostBasisMethod;
  openDataIssues?: PnlHealth['openDataIssues'];
  processing?: boolean;
  unpricedEventsCount?: number;
  unruledEventGroups?: PnlUnruledEventGroup[];
  unruledEventsCount?: number;
  updating?: boolean;
}>();

const emit = defineEmits<{
  'review-issues': [];
  'rule-saved': [];
}>();

interface InputRow {
  count: number;
  id: 'cost-basis' | 'data-issues' | 'missing-prices' | 'unpriced' | 'unruled';
  linkLabel: string;
  reviewIssues: boolean;
  text: string;
  to: RouteLocationRaw;
}

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const { kindLabel } = useDataIssuesFormat();

const detailsId = useId();
const expanded = ref<boolean>(false);
const unruledRef = useTemplateRef<InstanceType<typeof PnlUnruledEvents>>('unruledRef');
const unruledExpanded = ref<boolean>(false);
const unruledDialogOpen = ref<boolean>(false);

const pnlScopeQuery = computed<Record<string, string>>(() => pnlIssueQuery(filter));

const missingPriceCount = computed<number>(() => openDataIssues.byKind[IssueKind.MISSING_PRICE] ?? 0);
const missingPriceText = computed<string>(() => method === CostBasisMethod.FRANCE
  ? t('history.pnl.health.missing_prices_france', get(missingPriceCount))
  : t('history.pnl.health.missing_prices', get(missingPriceCount)));
const missingCostBasisCount = computed<number>(() => openDataIssues.byKind[IssueKind.MISSING_COST_BASIS] ?? 0);
const missingCostBasisText = computed<string>(() => method === CostBasisMethod.FRANCE
  ? t('history.pnl.health.missing_cost_basis_france', get(missingCostBasisCount))
  : t('history.pnl.health.missing_cost_basis', get(missingCostBasisCount)));

const otherIssuesCount = computed<number>(() =>
  openDataIssues.total - get(missingCostBasisCount) - get(missingPriceCount));

const otherIssueEntries = computed<[string, number][]>(() =>
  Object.entries(openDataIssues.byKind).filter(([kind, count]) =>
    count > 0
    && kind !== IssueKind.MISSING_COST_BASIS
    && kind !== IssueKind.MISSING_PRICE));

const otherIssuesBreakdown = computed<string>(() =>
  get(otherIssueEntries)
    .map(([kind, count]) => `${kindLabel(kind)}: ${formatCount(count)}`)
    .join(' · '));

const otherIssuesRoute = computed<RouteLocationRaw>(() => {
  const kinds = get(otherIssueEntries).map(([kind]) => kind);
  // The backend rejects a kind it no longer knows, so such a list opens unfiltered.
  const filterable = kinds.length > 0 && kinds.every(isKnownIssueKind);
  return dataIssuesRoute({
    ...(filterable ? { [DataIssuesFilterKeys.KIND]: kinds } : {}),
    ...get(pnlScopeQuery),
  });
});

const missingPriceRoute = computed<RouteLocationRaw>(() =>
  dataIssuesRoute({ [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_PRICE, ...get(pnlScopeQuery) }));

const showInlineUnruled = computed<boolean>(() => unruledEventGroups.length > 0 || get(unruledDialogOpen));

const rows = computed<InputRow[]>(() => {
  const items: InputRow[] = [];

  if (unpricedEventsCount > 0) {
    items.push({
      count: unpricedEventsCount,
      id: 'unpriced',
      linkLabel: t('history.pnl.health.inspect_unpriced'),
      reviewIssues: false,
      text: t('history.pnl.health.unpriced_events', unpricedEventsCount),
      to: buildCostBasisEventsRoute(filter ?? {}),
    });
  }

  if (get(missingPriceCount) > 0) {
    items.push({
      count: get(missingPriceCount),
      id: 'missing-prices',
      linkLabel: t('history.pnl.health.add_prices'),
      reviewIssues: true,
      text: get(missingPriceText),
      to: get(missingPriceRoute),
    });
  }

  if (get(missingCostBasisCount) > 0) {
    items.push({
      count: get(missingCostBasisCount),
      id: 'cost-basis',
      linkLabel: t('history.pnl.health.review_cost_basis'),
      reviewIssues: true,
      text: get(missingCostBasisText),
      to: dataIssuesRoute({ [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_COST_BASIS, ...get(pnlScopeQuery) }),
    });
  }

  if (!get(showInlineUnruled) && unruledEventsCount > 0) {
    items.push({
      count: unruledEventsCount,
      id: 'unruled',
      linkLabel: t('history.pnl.health.review_accounting_rules'),
      reviewIssues: false,
      text: t('history.pnl.health.unruled_events', unruledEventsCount),
      to: { name: '/settings/accounting/' },
    });
  }

  if (get(otherIssuesCount) > 0) {
    items.push({
      count: get(otherIssuesCount),
      id: 'data-issues',
      linkLabel: t('history.pnl.health.inspect_data_issues'),
      reviewIssues: true,
      text: items.length > 0 || get(showInlineUnruled)
        ? t('history.pnl.health.other_data_issues', get(otherIssuesCount))
        : t('history.pnl.health.open_data_issues', get(otherIssuesCount)),
      to: get(otherIssuesRoute),
    });
  }

  return items;
});

function toggle(): void {
  set(expanded, !get(expanded));
}

function reviewUnruled(): void {
  get(unruledRef)?.review();
}

defineExpose({ reviewUnruled });
</script>

<template>
  <RuiAlert
    v-if="rows.length > 0 || showInlineUnruled"
    type="warning"
    class="transition-opacity"
    :class="{ 'opacity-60 pointer-events-none select-none': updating }"
    :aria-busy="updating"
    :inert="updating"
    data-testid="pnl-incomplete-alert"
  >
    <div class="flex flex-col gap-2">
      <span class="font-medium">{{ t('history.pnl.health.incomplete_title') }}</span>
      <ul class="list-none p-0 m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-sm">
        <li
          v-for="row in rows"
          :key="row.id"
          class="col-span-2 grid grid-cols-subgrid items-baseline"
          :data-testid="`pnl-${row.id}-row`"
        >
          <span class="font-medium text-right tabular-nums">{{ formatCount(row.count) }}</span>
          <div class="flex flex-col items-start gap-x-4 sm:flex-row sm:items-baseline sm:justify-between">
            <button
              v-if="row.id === 'data-issues' && otherIssuesBreakdown"
              type="button"
              class="inline-flex items-center gap-1 min-h-6 text-left cursor-pointer rounded-sm focus-visible:focus-ring"
              :aria-expanded="expanded"
              :aria-controls="detailsId"
              data-testid="pnl-data-issues-toggle"
              @click="toggle()"
            >
              {{ row.text }}
              <RuiIcon
                name="lu-chevron-down"
                size="16"
                class="shrink-0 transition-transform"
                :class="{ '-rotate-90': !expanded }"
              />
            </button>
            <span v-else>{{ row.text }}</span>
            <PnlActionLink
              :to="row.to"
              :disabled="updating"
              size="sm"
              class="shrink-0"
              :data-testid="`pnl-${row.id}-link`"
              @navigate="row.reviewIssues && emit('review-issues')"
            >
              {{ row.linkLabel }}
            </PnlActionLink>
          </div>
          <p
            v-if="row.id === 'data-issues' && expanded"
            :id="detailsId"
            class="col-start-2 text-xs"
            data-testid="pnl-data-issues-breakdown"
          >
            {{ otherIssuesBreakdown }}
          </p>
        </li>
        <PnlUnruledEvents
          v-if="showInlineUnruled"
          ref="unruledRef"
          v-model:expanded="unruledExpanded"
          :groups="unruledEventGroups"
          :total-count="unruledEventsCount"
          :disabled="updating || processing"
          @dialog-open="unruledDialogOpen = $event"
          @saved="emit('rule-saved')"
        />
      </ul>
    </div>
  </RuiAlert>
</template>
