<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { MissingCostBasisGroup, MissingCostBasisSummary } from '@/modules/history/data-issues/schemas';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import DataIssueCostBasisGroupRow from '@/modules/history/data-issues/components/DataIssueCostBasisGroupRow.vue';
import { costBasisGroupKey } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';

const {
  defaultExpanded = false,
  disabled = false,
  reportFromTimestamp,
  summary,
} = defineProps<{
  summary: MissingCostBasisSummary;
  defaultExpanded?: boolean;
  disabled?: boolean;
  /** Report period start in seconds when PnL-scoped, to flag earlier root causes outside the window. */
  reportFromTimestamp?: number;
}>();

const emit = defineEmits<{
  'open-event': [route: RouteLocationRaw];
  'open-issue': [target: { issueId: number; sourceId?: number }];
}>();

const GROUPS_PER_PAGE = 5;

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const contentId = useId();
const expanded = ref<boolean>(defaultExpanded);
const visibleGroups = ref<number>(GROUPS_PER_PAGE);

const displayedGroups = computed<MissingCostBasisGroup[]>(() =>
  summary.groups.slice(0, get(visibleGroups)));

function openIssue(issueId: number, firstShortfallId: number): void {
  if (issueId === firstShortfallId)
    emit('open-issue', { issueId });
  else
    emit('open-issue', { issueId, sourceId: firstShortfallId });
}

watch(() => defaultExpanded, (next) => {
  set(expanded, next);
});

watch(() => summary.groupsCount, () => {
  set(visibleGroups, GROUPS_PER_PAGE);
});
</script>

<template>
  <section
    v-if="summary.groups.length > 0"
    class="flex flex-col gap-3 rounded-rui-card border border-default bg-rui-surface p-4"
    data-testid="data-issue-cost-basis-groups"
  >
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="flex flex-col gap-0.5">
        <h3 class="text-sm font-medium text-rui-text">
          {{ t('data_issues.cost_basis.groups_title') }}
        </h3>
        <p class="text-xs text-rui-text-secondary">
          {{ t('data_issues.cost_basis.groups_subtitle') }}
        </p>
      </div>
      <button
        type="button"
        class="inline-flex min-h-6 shrink-0 cursor-pointer items-center gap-1 rounded-sm text-xs font-medium text-rui-link hover:underline focus-visible:focus-ring"
        :aria-expanded="expanded"
        :aria-controls="contentId"
        data-testid="data-issue-cost-basis-groups-toggle"
        @click="expanded = !expanded"
      >
        {{ expanded ? t('data_issues.cost_basis.groups_hide') : t('data_issues.cost_basis.groups_show', { count: formatCount(summary.groupsCount) }) }}
        <RuiIcon
          :name="expanded ? 'lu-chevron-up' : 'lu-chevron-down'"
          size="16"
        />
      </button>
    </div>

    <div
      v-if="expanded"
      :id="contentId"
      class="flex flex-col"
    >
      <ul class="divide-y divide-rui-divider">
        <DataIssueCostBasisGroupRow
          v-for="group in displayedGroups"
          :key="costBasisGroupKey(group)"
          :group="group"
          :disabled="disabled"
          :report-from-timestamp="reportFromTimestamp"
          @open-issue="openIssue($event, group.firstShortfall.issueId)"
          @open-event="emit('open-event', $event)"
        />
      </ul>

      <div
        v-if="summary.groups.length > visibleGroups || summary.groupsCount > summary.groups.length"
        class="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-rui-divider pt-2"
      >
        <RuiButton
          v-if="summary.groups.length > visibleGroups"
          variant="text"
          size="sm"
          :disabled="disabled"
          data-testid="data-issue-cost-basis-groups-more"
          @click="visibleGroups += GROUPS_PER_PAGE"
        >
          {{ t('data_issues.cost_basis.groups_more', { shown: formatCount(visibleGroups), total: formatCount(summary.groups.length) }) }}
        </RuiButton>
        <span
          v-if="summary.groupsCount > summary.groups.length"
          class="text-caption text-rui-text-secondary"
        >
          {{ t('data_issues.cost_basis.groups_capped', { shown: formatCount(summary.groups.length), total: formatCount(summary.groupsCount) }) }}
        </span>
      </div>
    </div>
  </section>
</template>
