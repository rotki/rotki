<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { type DataTableColumn, RuiButton, RuiDataTable, RuiIcon, RuiTooltip, type TablePaginationData } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import DataIssueCardActions from '@/modules/history/data-issues/components/DataIssueCardActions.vue';
import DataIssueKindChip from '@/modules/history/data-issues/components/DataIssueKindChip.vue';
import DataIssueStateChip from '@/modules/history/data-issues/components/DataIssueStateChip.vue';
import DataIssueTableAsset from '@/modules/history/data-issues/components/DataIssueTableAsset.vue';
import { canResolveManually, IssueKind } from '@/modules/history/data-issues/constants';
import { useBalanceCheckLabel } from '@/modules/history/data-issues/use-balance-check-label';
import { costBasisLeadKind, costBasisTargetIssueId } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import { useIssueEventRoute } from '@/modules/history/data-issues/use-issue-retry-state';
import HistoryEventAccount from '@/modules/history/events/HistoryEventAccount.vue';
import LocationDisplay from '@/modules/history/LocationDisplay.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import TimeAgoDisplay from '@/modules/shell/components/display/TimeAgoDisplay.vue';

const pagination = defineModel<TablePaginationData>('pagination', { required: true });

const {
  costBasisOnly = false,
  emptyDescription,
  loading = false,
  report,
  rows,
  showClearFilters = false,
  spamAssessments,
  spamUnavailable = false,
} = defineProps<{
  costBasisOnly?: boolean;
  rows: DataIssue[];
  loading?: boolean;
  emptyDescription: string;
  report?: { pricesOnly: boolean };
  showClearFilters?: boolean;
  spamAssessments?: Readonly<Record<string, SpamAssessment>>;
  spamUnavailable?: boolean;
}>();

const emit = defineEmits<{
  'open': [issue: DataIssue];
  'open-issue': [target: { issueId: number; sourceId: number }];
  'goto': [route: RouteLocationRaw];
  'dismiss': [issue: DataIssue];
  'reopen': [issue: DataIssue];
  'retry': [issue: DataIssue];
  'resolve': [issue: DataIssue];
  'set-price': [issue: DataIssue];
  'clear-filters': [];
}>();

defineSlots<{
  /** The filters that narrow the table, shown in its toolbar above the rows. */
  toolbar?: () => any;
}>();

const { t } = useI18n({ useScope: 'global' });
const eventRoute = useIssueEventRoute();

const emptyState = useTableEmptyState({ fallback: () => ({ description: emptyDescription }) });

function isReportPrice(issue: DataIssue): boolean {
  return report !== undefined && issue.kind === IssueKind.MISSING_PRICE;
}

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
  if (costBasisOnly)
    return { label: t('data_issues.cost_basis.first_shortfall_badge') };
  return undefined;
}

const { issueCheckLabel } = useBalanceCheckLabel();
const headers = computed<DataTableColumn<DataIssue>[]>(() => report?.pricesOnly
  ? [
      { cellClass: 'max-w-50', key: 'asset', label: t('common.asset') },
      { key: 'createdAt', label: t('data_issues.headers.event_date') },
      { key: 'kind', label: t('data_issues.headers.impact') },
      { key: 'account', label: t('data_issues.headers.account_state') },
      { align: 'end', key: 'actions', label: '' },
    ]
  : [
      { key: 'kind', label: costBasisOnly ? t('data_issues.headers.context') : t('data_issues.headers.kind') },
      { cellClass: 'max-w-50', key: 'asset', label: t('common.asset') },
      { key: 'account', label: t('common.account') },
      { key: 'state', label: t('data_issues.headers.state') },
      { key: 'createdAt', label: report ? t('data_issues.headers.event_date') : t('data_issues.headers.detected') },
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
        v-if="!costBasisOnly && !report?.pricesOnly"
        :kind="row.kind"
      />
      <div
        v-if="issueCheckLabel(row)"
        class="text-caption text-rui-text-secondary"
        data-testid="data-issue-investigation"
      >
        {{ issueCheckLabel(row) }}
      </div>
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
          @click.stop="emit('open-issue', { issueId: costBasisContextBadge(row)!.targetIssueId!, sourceId: row.id })"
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
      <div
        v-if="isReportPrice(row)"
        class="flex flex-col items-start"
        data-testid="data-issue-price-impact"
      >
        <template v-if="row.missingPriceImpact">
          <span>
            {{ row.missingPriceImpact.direct ? t('data_issues.price_impact.direct') : t('data_issues.price_impact.related') }}
          </span>
          <button
            type="button"
            class="text-caption text-rui-link min-h-6 hover:underline"
            data-testid="data-issue-affected-events"
            @click.stop="emit('open', row)"
          >
            {{ t('data_issues.price_impact.affected', { count: row.missingPriceImpact.affectedEventsCount }, row.missingPriceImpact.affectedEventsCount) }}
          </button>
        </template>
        <span v-else>{{ t('data_issues.price_impact.unknown') }}</span>
      </div>
    </template>
    <template #item.asset="{ row }">
      <DataIssueTableAsset
        v-if="row.asset"
        :asset="row.asset"
        :assessment="spamAssessments?.[row.asset]"
        :price-issue="isReportPrice(row) ? row : undefined"
      />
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
        <DataIssueStateChip
          v-if="report?.pricesOnly"
          :state="row.state"
        />
      </div>
    </template>
    <template #item.state="{ row }">
      <DataIssueStateChip :state="row.state" />
    </template>
    <template #item.createdAt="{ row }">
      <div
        v-if="report"
        class="flex flex-col items-start gap-1"
      >
        <DateDisplay
          v-if="row.eventIdentifier !== null || isReportPrice(row)"
          :timestamp="row.tsEnd || row.tsStart"
          milliseconds
          no-time
        />
        <span class="text-caption text-rui-text-secondary">
          {{ t('data_issues.headers.detected') }} <TimeAgoDisplay :timestamp="row.createdAt" />
        </span>
      </div>
      <TimeAgoDisplay
        v-else
        :timestamp="row.createdAt"
      />
    </template>
    <template #item.actions="{ row }">
      <div class="flex items-center justify-end gap-0.5">
        <RuiButton
          v-if="isReportPrice(row) && (row.asset || row.priceAsset) && canResolveManually(row.state)"
          color="primary"
          size="sm"
          variant="outlined"
          data-testid="data-issue-set-price"
          :aria-label="t('data_issues.price_impact.set_price', { id: row.id })"
          @click.stop="emit('set-price', row)"
        >
          {{ t('data_issues.inline_actions.set_price') }}
        </RuiButton>
        <DataIssueCardActions
          v-else
          class="text-rui-text-secondary transition-opacity [tr:not(:hover)_&:not(:focus-within)]:opacity-0 motion-reduce:transition-none"
          :issue="row"
          :event-route="eventRoute(row)"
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
