<script setup lang="ts">
import type { StateCounts } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import AccountingAssistant from '@/modules/history/data-issues/components/AccountingAssistant.vue';
import { IssueState, STATE_META } from '@/modules/history/data-issues/constants';
import { useDataIssuesFormat } from '@/modules/history/data-issues/use-data-issues-format';

const { activeStates, confirmedActive = false, confirmedCount = 0, counts, failed = false, ready = false } = defineProps<{
  counts: StateCounts;
  activeStates: string[];
  confirmedCount?: number;
  confirmedActive?: boolean;
  /** The counts could not be refreshed, so zeros do not mean all clear. */
  failed?: boolean;
  /** History processing has completed and is current, so zero open issues means all clear. */
  ready?: boolean;
}>();

const emit = defineEmits<{
  'select': [state: IssueState];
  'select-confirmed': [];
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const { stateLabel } = useDataIssuesFormat();

const SUMMARY_STATES: IssueState[] = [
  IssueState.OPEN,
  IssueState.AUTO_REMEDIATING,
  IssueState.UNRESOLVED,
];

const selectedStates = computed<string[]>(() => activeStates);

const cards = computed(() => SUMMARY_STATES.map((state) => {
  const meta = STATE_META[state];
  return {
    active: !confirmedActive && get(selectedStates).length === 1 && get(selectedStates)[0] === state,
    busy: meta.busy === true,
    color: meta.color === 'grey' ? undefined : meta.color,
    count: counts[state],
    icon: meta.icon,
    label: stateLabel(state),
    state,
  };
}));

const hasIssues = computed<boolean>(() => SUMMARY_STATES.some(state => counts[state] > 0));
const allClear = computed<boolean>(() => ready && !failed && !get(hasIssues));

/** A zero left by a failed count is unknown, so it shows as a dash rather than as "none". */
function countLabel(count: number): string {
  return failed && count === 0 ? '-' : formatCount(count);
}
</script>

<template>
  <div
    class="grid grid-cols-2 sm:grid-cols-4 gap-2 sm:gap-4"
    data-testid="data-issue-summary"
  >
    <button
      v-for="card in cards"
      :key="card.state"
      type="button"
      class="flex flex-col items-start gap-1 p-4 text-left rounded-rui-card border bg-rui-surface transition-colors hover:bg-rui-hover focus-visible:outline-2 focus-visible:outline-rui-primary"
      :class="card.active ? 'border-rui-primary ring-1 ring-rui-primary' : 'border-rui-divider'"
      :aria-pressed="card.active"
      data-testid="data-issue-summary-card"
      :data-key="card.state"
      @click="emit('select', card.state)"
    >
      <span class="flex items-center gap-1.5 min-h-6 text-sm text-rui-text-secondary">
        <RuiIcon
          :name="card.icon"
          :color="card.color"
          size="16"
          :class="{ 'animate-spin': card.busy && card.count > 0 }"
        />
        {{ card.label }}
      </span>
      <span class="text-h5 font-semibold text-rui-text tabular-nums">{{ countLabel(card.count) }}</span>
    </button>

    <button
      type="button"
      class="flex flex-col items-start gap-1 p-4 text-left rounded-rui-card border bg-rui-surface transition-colors hover:bg-rui-hover focus-visible:outline-2 focus-visible:outline-rui-primary"
      :class="confirmedActive ? 'border-rui-primary ring-1 ring-rui-primary' : 'border-rui-divider'"
      :aria-pressed="confirmedActive"
      data-testid="data-issue-summary-card"
      data-key="confirmed"
      @click="emit('select-confirmed')"
    >
      <span class="flex items-center gap-1.5 min-h-6 text-sm text-rui-text-secondary">
        <RuiIcon
          name="lu-shield-check"
          color="success"
          size="16"
        />
        {{ t('data_issues.filter.confirmed') }}
      </span>
      <span class="text-h5 font-semibold text-rui-text tabular-nums">{{ countLabel(confirmedCount) }}</span>
    </button>

    <div
      v-if="allClear"
      class="col-span-full text-caption text-rui-text-secondary flex items-center gap-1.5"
    >
      <RuiIcon
        name="lu-circle-check"
        color="success"
        size="16"
      />
      {{ t('data_issues.summary.all_clear') }}
    </div>
    <AccountingAssistant
      v-if="hasIssues"
      class="col-span-full"
      context="triage"
    />
  </div>
</template>
