<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { type DataTableColumn, RuiButton, RuiDataTable, RuiIcon, RuiTooltip, type TablePaginationData } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import { useSpamMarker } from '@/modules/assets/spam/use-spam-marker';
import { useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import DataIssueCardActions from '@/modules/history/data-issues/components/DataIssueCardActions.vue';
import DataIssueKindChip from '@/modules/history/data-issues/components/DataIssueKindChip.vue';
import DataIssueStateChip from '@/modules/history/data-issues/components/DataIssueStateChip.vue';
import { costBasisLeadKind, costBasisTargetIssueId } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import { useIssueEventRoute } from '@/modules/history/data-issues/use-issue-retry-state';
import HistoryEventAccount from '@/modules/history/events/HistoryEventAccount.vue';
import LocationDisplay from '@/modules/history/LocationDisplay.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import TimeAgoDisplay from '@/modules/shell/components/display/TimeAgoDisplay.vue';

const pagination = defineModel<TablePaginationData>('pagination', { required: true });

const {
  emptyDescription,
  loading = false,
  rows,
  showClearFilters = false,
  spamAssessments,
  spamUnavailable = false,
} = defineProps<{
  rows: DataIssue[];
  loading?: boolean;
  emptyDescription: string;
  showClearFilters?: boolean;
  spamAssessments?: Readonly<Record<string, SpamAssessment>>;
  spamUnavailable?: boolean;
}>();

const emit = defineEmits<{
  'open': [issue: DataIssue];
  'open-issue': [issueId: number];
  'goto': [route: RouteLocationRaw];
  'dismiss': [issue: DataIssue];
  'reopen': [issue: DataIssue];
  'retry': [issue: DataIssue];
  'resolve': [issue: DataIssue];
  'clear-filters': [];
}>();

defineSlots<{
  /** The filters that narrow the table, shown in its toolbar above the rows. */
  toolbar?: () => any;
}>();

const { t } = useI18n({ useScope: 'global' });
const eventRoute = useIssueEventRoute();

const emptyState = useTableEmptyState({ fallback: () => ({ description: emptyDescription }) });

/** Deep-link to the offending history event for a row's quick "go to event" action. */
function eventRouteFor(issue: DataIssue): RouteLocationRaw | undefined {
  return eventRoute(issue);
}

const { spamMarker } = useSpamMarker();

const costBasisOnly = computed<boolean>(() =>
  rows.length > 0 && rows.every(row => row.missingCostBasisContext !== undefined));

function costBasisContextBadge(issue: DataIssue): { label: string; targetIssueId?: number; warning?: boolean } | undefined {
  if (!issue.missingCostBasisContext)
    return undefined;
  const ctx = issue.missingCostBasisContext;
  const lead = costBasisLeadKind(ctx, issue.id);
  const targetIssueId = costBasisTargetIssueId(ctx, issue.id);
  if (lead === 'balance_stop')
    return { label: t('data_issues.cost_basis.balance_stop_badge'), targetIssueId, warning: true };
  if (lead === 'first_shortfall')
    return { label: t('data_issues.cost_basis.earlier_shortfall_badge'), targetIssueId };
  if (lead === 'balance_mismatch')
    return { label: t('data_issues.cost_basis.balance_mismatch_badge'), targetIssueId };
  if (get(costBasisOnly))
    return { label: t('data_issues.cost_basis.first_shortfall_badge') };
  return undefined;
}

const headers = computed<DataTableColumn<DataIssue>[]>(() => [
  { key: 'kind', label: get(costBasisOnly) ? t('data_issues.headers.context') : t('data_issues.headers.kind') },
  { cellClass: 'max-w-50', key: 'asset', label: t('common.asset') },
  { key: 'account', label: t('common.account') },
  { key: 'state', label: t('data_issues.headers.state') },
  { key: 'createdAt', label: t('data_issues.headers.detected') },
  { align: 'end', key: 'actions', label: '' },
]);
</script>

<template>
  <RuiDataTable
    v-model:pagination.external="pagination"
    dense
    outlined
    :cols="headers"
    :loading="loading"
    :rows="rows"
    row-attr="id"
    :empty="emptyState"
    data-testid="data-issues-table"
  >
    <template #toolbar>
      <slot name="toolbar" />
    </template>
    <template #status>
      <div
        v-if="spamUnavailable"
        class="px-4 pt-2 text-caption text-rui-text-secondary"
        data-testid="data-issues-spam-unavailable"
      >
        {{ t('spam_estimate.unavailable_notice') }}
      </div>
    </template>
    <template #item.kind="{ row }">
      <DataIssueKindChip
        v-if="!costBasisOnly"
        :kind="row.kind"
      />
      <div
        v-if="costBasisContextBadge(row)"
        class="flex flex-col items-start"
        data-testid="data-issue-cost-basis-context-cell"
      >
        <button
          v-if="costBasisContextBadge(row)!.targetIssueId !== undefined"
          type="button"
          class="inline-flex min-h-6 cursor-pointer items-center gap-1 rounded-sm text-caption hover:underline focus-visible:focus-ring"
          :class="costBasisContextBadge(row)!.warning ? 'text-rui-warning' : 'text-rui-link'"
          data-testid="data-issue-cost-basis-context-link"
          @click.stop="emit('open-issue', costBasisContextBadge(row)!.targetIssueId!)"
        >
          <RuiIcon
            v-if="costBasisContextBadge(row)!.warning"
            name="lu-triangle-alert"
            size="13"
          />
          {{ costBasisContextBadge(row)!.label }}
        </button>
        <span
          v-else
          class="text-caption"
          :class="costBasisContextBadge(row)!.warning ? 'text-rui-warning' : 'text-rui-text-secondary'"
        >
          {{ costBasisContextBadge(row)!.label }}
        </span>
      </div>
    </template>
    <template #item.asset="{ row }">
      <div
        v-if="row.asset"
        class="flex items-center min-w-0"
      >
        <AssetDetails
          class="min-w-0 max-w-full"
          :asset="row.asset"
          :display="{ ring: spamMarker(row.asset, spamAssessments?.[row.asset])?.ring }"
        >
          <template
            v-if="spamMarker(row.asset, spamAssessments?.[row.asset])"
            #subtitle
          >
            <SpamLabel
              :assessment="spamAssessments?.[row.asset]"
              :marked="spamMarker(row.asset, spamAssessments?.[row.asset])?.marked"
            />
          </template>
        </AssetDetails>
      </div>
      <span
        v-else
        class="text-rui-text-secondary"
      >
        -
      </span>
    </template>
    <template #item.account="{ row }">
      <div class="flex flex-col items-start gap-0.5">
        <HistoryEventAccount
          v-if="row.locationLabel"
          :location="row.location"
          :location-label="row.locationLabel"
        />
        <LocationDisplay
          v-else
          :identifier="row.location"
        />
        <CounterpartyDisplay
          v-if="row.protocol"
          class="text-caption text-rui-text-secondary"
          :counterparty="row.protocol"
        />
      </div>
    </template>
    <template #item.state="{ row }">
      <DataIssueStateChip :state="row.state" />
    </template>
    <template #item.createdAt="{ row }">
      <TimeAgoDisplay :timestamp="row.createdAt" />
    </template>
    <template #item.actions="{ row }">
      <div class="flex items-center justify-end gap-0.5">
        <DataIssueCardActions
          class="text-rui-text-secondary transition-opacity [tr:not(:hover)_&:not(:focus-within)]:opacity-0 motion-reduce:transition-none"
          :issue="row"
          :event-route="eventRouteFor(row)"
          @goto="emit('goto', $event)"
          @dismiss="emit('dismiss', $event)"
          @reopen="emit('reopen', $event)"
          @retry="emit('retry', $event)"
          @resolve="emit('resolve', $event)"
        />
        <RuiTooltip :open-delay="300">
          <template #activator>
            <RuiButton
              variant="text"
              icon
              size="sm"
              :aria-label="t('data_issues.view_details')"
              data-testid="data-issues-view-details"
              @click.stop="emit('open', row)"
            >
              <RuiIcon
                name="lu-chevron-right"
                size="18"
                class="text-rui-text-secondary"
              />
            </RuiButton>
          </template>
          {{ t('data_issues.view_details') }}
        </RuiTooltip>
      </div>
    </template>

    <template
      v-if="showClearFilters"
      #empty-description
    >
      <div class="flex flex-col items-center gap-2 py-2">
        <span>{{ emptyState.description }}</span>
        <RuiButton
          size="sm"
          variant="text"
          color="primary"
          @click="emit('clear-filters')"
        >
          {{ t('data_issues.empty.clear_filters') }}
        </RuiButton>
      </div>
    </template>
  </RuiDataTable>
</template>
