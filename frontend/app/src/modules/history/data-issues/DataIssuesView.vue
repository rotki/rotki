<script setup lang="ts">
import { RuiAlert, RuiButton, RuiIcon, RuiProgress, RuiTooltip } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, onMounted } from 'vue';
import { useI18n } from 'vue-i18n';
import PillFilterBar from '@/modules/core/table/pill/PillFilterBar.vue';
import DataIssueCostBasisGroups from '@/modules/history/data-issues/components/DataIssueCostBasisGroups.vue';
import DataIssueDetailDrawer from '@/modules/history/data-issues/components/DataIssueDetailDrawer.vue';
import DataIssueRemediationModals from '@/modules/history/data-issues/components/DataIssueRemediationModals.vue';
import DataIssuesPnlReview from '@/modules/history/data-issues/components/DataIssuesPnlReview.vue';
import DataIssuesProcessingState from '@/modules/history/data-issues/components/DataIssuesProcessingState.vue';
import DataIssuesTable from '@/modules/history/data-issues/components/DataIssuesTable.vue';
import DataIssueSummaryBar from '@/modules/history/data-issues/components/DataIssueSummaryBar.vue';
import ResolveManuallyDialog from '@/modules/history/data-issues/components/ResolveManuallyDialog.vue';
import DataIssuesTabs from '@/modules/history/data-issues/DataIssuesTabs.vue';
import { useDataIssuesDeepLink } from '@/modules/history/data-issues/use-data-issues-deep-link';
import { useDataIssuesPageList } from '@/modules/history/data-issues/use-data-issues-page-list';
import { useDataIssuesSpamAssessments } from '@/modules/history/data-issues/use-data-issues-spam-assessments';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

defineOptions({
  inheritAttrs: false,
});

const { mainPage = false } = defineProps<{
  mainPage?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });

const {
  activeRemediationAction,
  succeededRemediationAction,
  activeStates,
  clearFilters,
  clearPnlScope,
  collection: state,
  combinedActionFailure,
  confirmedActive,
  confirmedCount,
  costBasisOnly,
  costBasisSummary,
  counts,
  detect,
  detectFailure,
  detecting,
  dismissInlinePanels,
  drawerBusy,
  drawerFailure,
  fetchIssue,
  fields,
  hasActiveFilters,
  healthError,
  healthFailed,
  isAllClear,
  isChecking,
  isEmpty,
  isSummaryReady,
  isWaitingForProcessing,
  modelActionBusy,
  modelDrawerOpen,
  modelEventForm,
  modelFilters,
  modelMatchingOpen,
  modelPagination,
  modelPriceUpdate,
  modelResolveOpen,
  modelSelectedIssue,
  modelSubModalOpen,
  navigateTo,
  openRelatedIssue,
  previousIssueId,
  onDismiss,
  onReopen,
  onResolveConfirm,
  onResolveRequest,
  onRetry,
  openDetail,
  pillLabels,
  pnlReview,
  pnlScope,
  processingStatus,
  processNow,
  reloadAll,
  remediationModalOpen,
  resolveFailure,
  returnToPreviousIssue,
  runRemediation,
  selectConfirmed,
  selectState,
  showLoading,
  showWaitingForProcessing,
  summaryFailed,
} = useDataIssuesPageList(() => mainPage);

const { clearIssueQuery, deepLinkError } = useDataIssuesDeepLink({
  drawerOpen: modelDrawerOpen,
  enabled: () => mainPage,
  fetchIssue,
  openDetail,
});

type ListedDataIssue = Parameters<typeof openDetail>[0];

/** Includes a deep-linked issue outside the current page without changing the array reference for page rows. */
const assessedIssues = computed<ListedDataIssue[]>(() => {
  const rows = get(state).data;
  const selected = get(modelSelectedIssue);
  if (!selected || rows.some(row => row.id === selected.id))
    return rows;
  return [...rows, selected];
});

const { assessments: spamAssessments, getSpamAssessment, status: spamStatus } = useDataIssuesSpamAssessments(assessedIssues);

const expandCostBasisGroupsByDefault = computed<boolean>(() => {
  const summary = get(costBasisSummary);
  if (!get(pnlScope) || !summary)
    return false;
  return summary.groups.some(group => group.matchingIssuesCount > 1 || group.balanceStop?.appliesToFirstShortfall);
});

const emptyDescription = computed<string>(() =>
  get(hasActiveFilters)
    ? t('data_issues.empty.filtered')
    : t('data_issues.empty.none'),
);

/**
 * Opens the resolve dialog against one row's issue.
 *
 * @remarks
 * A single resolve dialog serves every row and acts on whichever issue is selected, so the
 * selection has to be set before it opens.
 */
function onResolveFromRow(issue: ListedDataIssue): void {
  set(modelSelectedIssue, issue);
  onResolveRequest();
}

/** Expose the report's processing action once a price has been saved from the drawer. */
async function onRemediationSaved(): Promise<void> {
  if (get(pnlReview) && get(modelPriceUpdate))
    set(modelDrawerOpen, false);
  await reloadAll();
}

/**
 * Closes the overlay and pinned copies of this list when it is shown as a page.
 *
 * @remarks
 * The dedicated page supersedes them. Leaving them open would show the user the same issues twice,
 * in two places that then have to be dismissed separately.
 */
function dismissCopiesSupersededByThisPage(): void {
  if (mainPage)
    dismissInlinePanels();
}

onMounted(async () => {
  dismissCopiesSupersededByThisPage();
  await reloadAll();
});
</script>

<template>
  <TablePageLayout
    :hide-header="!mainPage"
    :child="!mainPage"
    :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.data_issues')]"
    v-bind="$attrs"
  >
    <template #buttons>
      <DataIssuesTabs :report-scoped="!!pnlReview" />
      <RuiTooltip :open-delay="400">
        <template #activator>
          <RuiButton
            variant="outlined"
            color="primary"
            :loading="showLoading"
            data-testid="data-issues-refresh"
            @click="reloadAll()"
          >
            <template #prepend>
              <RuiIcon name="lu-refresh-ccw" />
            </template>
            {{ t('common.refresh') }}
          </RuiButton>
        </template>
        {{ t('data_issues.refresh_tooltip') }}
      </RuiTooltip>

      <RuiTooltip :open-delay="400">
        <template #activator>
          <RuiButton
            variant="outlined"
            color="primary"
            :loading="detecting"
            data-testid="data-issues-detect"
            @click="detect()"
          >
            <template #prepend>
              <RuiIcon name="lu-scale" />
            </template>
            {{ t('data_issues.detect.action') }}
          </RuiButton>
        </template>
        {{ t('data_issues.detect.tooltip') }}
      </RuiTooltip>
    </template>

    <FailureStrip
      v-if="detectFailure"
      class="mb-4"
      :title="detectFailure.title"
      :failure="detectFailure.failure"
      data-testid="data-issues-detect-failure"
      @retry="detect()"
    />

    <FailureStrip
      v-if="healthFailed"
      class="mb-4"
      :title="t('data_issues.health.error')"
      :failure="healthError"
      data-testid="data-issues-health-failure"
      @retry="reloadAll()"
    />

    <RuiAlert
      v-if="deepLinkError"
      class="mb-4"
      type="warning"
      closeable
      data-testid="data-issues-deep-link-error"
      @close="clearIssueQuery()"
    >
      {{ deepLinkError }}
    </RuiAlert>

    <div
      v-if="isChecking"
      class="flex flex-1 items-center justify-center py-12"
      aria-busy="true"
      data-testid="data-issues-checking"
    >
      <RuiProgress
        variant="indeterminate"
        circular
        color="primary"
        size="32"
      />
    </div>

    <NoDataScreen
      v-else-if="isAllClear"
      full
      variant="success"
      icon="lu-shield-check"
      data-testid="data-issues-all-clear"
    >
      <template #title>
        {{ t('data_issues.empty.all_clear_title') }}
      </template>
      {{ t('data_issues.empty.all_clear_subtitle') }}
    </NoDataScreen>

    <DataIssuesProcessingState
      v-else-if="showWaitingForProcessing"
      variant="screen"
      :status="processingStatus"
      @process="processNow()"
    />

    <div
      v-else
      class="flex flex-col gap-4"
    >
      <DataIssuesProcessingState
        v-if="isWaitingForProcessing"
        variant="banner"
        :status="processingStatus"
        @process="processNow()"
      />

      <DataIssuesPnlReview
        v-if="pnlReview"
        :review="pnlReview"
        @clear="clearPnlScope()"
      />
      <DataIssueSummaryBar
        v-else
        :counts="counts"
        :confirmed-count="confirmedCount"
        :confirmed-active="confirmedActive"
        :failed="summaryFailed"
        :ready="isSummaryReady"
        :active-states="activeStates"
        @select="selectState($event)"
        @select-confirmed="selectConfirmed()"
      />

      <FailureStrip
        v-if="combinedActionFailure && !modelDrawerOpen"
        :title="combinedActionFailure.title"
        :failure="combinedActionFailure.failure"
        data-testid="data-issues-action-failure"
      />

      <DataIssueCostBasisGroups
        v-if="costBasisSummary && costBasisSummary.groups.length > 0"
        :summary="costBasisSummary"
        :default-expanded="expandCostBasisGroupsByDefault"
        :report-from-timestamp="pnlScope?.fromTimestamp"
        :disabled="drawerBusy"
        @open-issue="openRelatedIssue($event.issueId, $event.sourceId)"
        @open-event="navigateTo($event)"
      />

      <DataIssuesTable
        v-model:pagination="modelPagination"
        :cost-basis-only="costBasisOnly"
        :rows="state.data"
        :report="pnlReview"
        :spam-assessments="spamAssessments"
        :spam-unavailable="spamStatus === 'unavailable'"
        :loading="showLoading"
        :empty-description="emptyDescription"
        :show-clear-filters="isEmpty && hasActiveFilters"
        @open="openDetail($event)"
        @open-issue="openRelatedIssue($event.issueId, $event.sourceId)"
        @goto="navigateTo($event)"
        @dismiss="onDismiss($event.id)"
        @reopen="onReopen($event.id)"
        @retry="onRetry($event.id)"
        @set-price="runRemediation({ action: 'set_manual_price', issue: $event })"
        @resolve="onResolveFromRow($event)"
        @clear-filters="clearFilters()"
      >
        <template #toolbar>
          <PillFilterBar
            v-model:matches="modelFilters"
            class="flex-1 min-w-64"
            :fields="fields"
            :labels="pillLabels"
          />
        </template>
      </DataIssuesTable>
    </div>

    <DataIssueDetailDrawer
      v-model="modelDrawerOpen"
      :issue="modelSelectedIssue"
      :active-action="activeRemediationAction"
      :succeeded-action="succeededRemediationAction"
      :spam-assessment="getSpamAssessment(modelSelectedIssue?.asset)"
      :busy="drawerBusy"
      :modal-open="remediationModalOpen || modelResolveOpen"
      :failure="drawerFailure"
      :review-context="{ previousIssueId, reportFromTimestamp: pnlScope?.fromTimestamp }"
      @dismiss="onDismiss($event)"
      @open-issue="openRelatedIssue($event)"
      @remediate="runRemediation($event)"
      @reopen="onReopen($event)"
      @retry="onRetry($event)"
      @resolve="onResolveRequest()"
      @return-previous="returnToPreviousIssue()"
    />

    <ResolveManuallyDialog
      v-model="modelResolveOpen"
      :loading="modelActionBusy"
      :failure="resolveFailure"
      @confirm="onResolveConfirm($event)"
    />

    <DataIssueRemediationModals
      v-model:price-update="modelPriceUpdate"
      v-model:event-form="modelEventForm"
      v-model:matching-open="modelMatchingOpen"
      v-model:sub-modal-open="modelSubModalOpen"
      @saved="onRemediationSaved()"
    />
  </TablePageLayout>
</template>
