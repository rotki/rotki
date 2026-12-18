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
import { useIssueEventRoute } from '@/modules/history/data-issues/use-issue-retry-state';
import HistoryEventAccount from '@/modules/history/events/HistoryEventAccount.vue';
import LocationDisplay from '@/modules/history/LocationDisplay.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import TimeAgoDisplay from '@/modules/shell/components/display/TimeAgoDisplay.vue';

const pagination = defineModel<TablePaginationData>('pagination', { required: true });

const {
  emptyDescription,
  loading = false,
  pricesOnly = false,
  reportScoped = false,
  rows,
  showClearFilters = false,
  spamAssessments,
  spamUnavailable = false,
} = defineProps<{
  rows: DataIssue[];
  loading?: boolean;
  emptyDescription: string;
  pricesOnly?: boolean;
  reportScoped?: boolean;
  showClearFilters?: boolean;
  spamAssessments?: Readonly<Record<string, SpamAssessment>>;
  spamUnavailable?: boolean;
}>();

const emit = defineEmits<{
  'open': [issue: DataIssue];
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
  return reportScoped && issue.kind === IssueKind.MISSING_PRICE;
}

const headers = computed<DataTableColumn<DataIssue>[]>(() => pricesOnly
  ? [
      { key: 'asset', label: t('common.asset') },
      { key: 'createdAt', label: t('data_issues.headers.event_date') },
      { key: 'kind', label: t('data_issues.headers.impact') },
      { key: 'account', label: t('data_issues.headers.account_state') },
      { align: 'end', key: 'actions', label: '' },
    ]
  : [
      { key: 'kind', label: t('data_issues.headers.kind') },
      { key: 'asset', label: t('common.asset') },
      { key: 'account', label: t('common.account') },
      { key: 'protocol', label: t('data_issues.headers.protocol') },
      { key: 'state', label: t('data_issues.headers.state') },
      { key: 'createdAt', label: reportScoped ? t('data_issues.headers.event_date') : t('data_issues.headers.detected') },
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
        v-if="!pricesOnly"
        :kind="row.kind"
      />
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
      <div class="flex flex-col items-start gap-1">
        <HistoryEventAccount
          v-if="row.locationLabel"
          :location="row.location"
          :location-label="row.locationLabel"
        />
        <LocationDisplay
          v-else
          :identifier="row.location"
        />
        <DataIssueStateChip
          v-if="pricesOnly"
          :state="row.state"
        />
      </div>
    </template>
    <template #item.protocol="{ row }">
      <CounterpartyDisplay
        v-if="row.protocol"
        :counterparty="row.protocol"
      />
      <span
        v-else
        class="text-rui-text-secondary"
      >
        -
      </span>
    </template>
    <template #item.state="{ row }">
      <DataIssueStateChip :state="row.state" />
    </template>
    <template #item.createdAt="{ row }">
      <div
        v-if="reportScoped"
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
