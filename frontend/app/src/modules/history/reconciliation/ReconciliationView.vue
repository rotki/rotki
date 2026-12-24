<script setup lang="ts">
import { RuiAlert, RuiButton, RuiIcon, RuiProgress, RuiTab, RuiTabs, RuiTextField } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { addAccountLink } from '@/modules/accounts/add-account-link';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import DataIssuesTabs from '@/modules/history/data-issues/DataIssuesTabs.vue';
import BucketTraceDrawer from '@/modules/history/reconciliation/components/BucketTraceDrawer.vue';
import ReconciliationHeader from '@/modules/history/reconciliation/components/ReconciliationHeader.vue';
import ReconciliationStatusBar from '@/modules/history/reconciliation/components/ReconciliationStatusBar.vue';
import ReconciliationTable from '@/modules/history/reconciliation/components/ReconciliationTable.vue';
import { useInspectedBucket } from '@/modules/history/reconciliation/use-inspected-bucket';
import { totalBuckets } from '@/modules/history/reconciliation/use-reconciliation-rows';
import { useReconciliationView } from '@/modules/history/reconciliation/use-reconciliation-view';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const { inspectedBucket, inspectTrace, modelTraceOpen, refreshFailure, refreshing, removed, retry } = useInspectedBucket();

const {
  accounts,
  attention,
  checkError,
  checkLabel,
  checkNotice,
  checkNow,
  clearFilters,
  details,
  detecting,
  expandAccount,
  filterFailure,
  filterLoading,
  hasActiveFilters,
  hasNoAccounts,
  hiddenBalanceCount,
  hiddenSummary,
  isNeverCompared,
  isProcessing,
  lastComparedAt,
  loadMore,
  markSpam,
  modelAccountFilter,
  modelAssetFilter,
  openIssue,
  refresh,
  retryAccount,
  retryFilter,
  selectView,
  summary,
  summaryFailure,
  summaryLoading,
  summaryUnavailable,
  totals,
  view,
  visible,
} = useReconciliationView();

const neverCheckedDescription = computed<string>(() => {
  if (get(isProcessing))
    return t('data_issues.reconciliation.empty.waiting_processing');
  if (get(summary)?.stale)
    return t('data_issues.reconciliation.empty.waiting_stale');
  if (totalBuckets(get(totals)) === 0)
    return t('data_issues.reconciliation.empty.waiting_no_balances');
  return t('data_issues.reconciliation.empty.never_checked');
});
</script>

<template>
  <TablePageLayout
    :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.data_issues')]"
  >
    <template #buttons>
      <DataIssuesTabs />
    </template>

    <div class="flex flex-col gap-4">
      <RuiAlert
        v-if="removed"
        type="info"
      >
        {{ t('data_issues.reconciliation.trace.removed') }}
      </RuiAlert>
      <NoDataScreen
        v-if="summaryUnavailable"
        full
        icon="lu-scale"
        data-testid="reconciliation-unavailable"
      >
        <template #title>
          {{ t('data_issues.reconciliation.unavailable.title') }}
        </template>
        {{ t('data_issues.reconciliation.unavailable.description') }}
      </NoDataScreen>

      <div
        v-else-if="summaryLoading && !summary"
        class="rounded-rui-card border border-default bg-white dark:bg-rui-grey-900 p-4"
        data-testid="reconciliation-loading"
      >
        <RuiProgress
          variant="indeterminate"
          color="primary"
          data-testid="reconciliation-loading-progress"
        />
      </div>

      <FailureStrip
        v-else-if="summaryFailure !== undefined && !summary"
        :title="t('data_issues.reconciliation.failure.load')"
        :failure="summaryFailure"
        data-testid="reconciliation-summary-error"
        @retry="refresh()"
      />

      <NoDataScreen
        v-else-if="hasNoAccounts"
        full
        icon="lu-wallet"
        data-testid="reconciliation-no-accounts"
      >
        <template #title>
          {{ t('data_issues.reconciliation.empty.no_accounts_title') }}
        </template>
        <div class="flex flex-col items-center gap-4">
          <span>{{ t('data_issues.reconciliation.empty.no_accounts') }}</span>
          <RouterLink :to="addAccountLink({ addresses: [] })">
            <RuiButton
              color="primary"
              data-testid="reconciliation-add-account"
            >
              <template #prepend>
                <RuiIcon name="lu-plus" />
              </template>
              {{ t('data_issues.reconciliation.empty.add_account') }}
            </RuiButton>
          </RouterLink>
        </div>
      </NoDataScreen>

      <template v-else-if="summary">
        <FailureStrip
          v-if="summaryFailure !== undefined"
          :title="t('data_issues.reconciliation.failure.refresh')"
          :failure="summaryFailure"
          data-testid="reconciliation-summary-stale"
          @retry="refresh()"
        />

        <div
          class="flex flex-col gap-4"
          :class="{ 'opacity-70': summary.stale || isProcessing }"
          data-testid="reconciliation-content"
        >
          <ReconciliationHeader
            :totals="totals"
            :last-compared-at="lastComparedAt"
            :detecting="detecting"
            :disabled="isProcessing || (summary.stale && !summary.checkBlocker) || summaryLoading"
            :check-label="checkLabel"
            :stale="summary.stale"
            :processing="isProcessing"
            :feedback="{ error: checkError, notice: checkNotice }"
            @check="checkNow()"
          />

          <ReconciliationStatusBar
            v-if="totalBuckets(totals) > 0"
            :totals="totals"
          />

          <div class="flex flex-wrap items-center gap-3">
            <RuiTabs
              variant="segmented"
              :model-value="view"
              class="mr-auto"
              data-testid="reconciliation-view-switch"
              @update:model-value="selectView($event)"
            >
              <RuiTab value="attention">
                {{ t('data_issues.reconciliation.view.attention', { count: formatCount(attention) }, attention) }}
              </RuiTab>
              <RuiTab value="all">
                {{ t('data_issues.reconciliation.view.all', { count: formatCount(totalBuckets(totals)) }, totalBuckets(totals)) }}
              </RuiTab>
            </RuiTabs>

            <RuiTextField
              v-model="modelAssetFilter"
              dense
              clearable
              details="hidden"
              prepend-icon="lu-search"
              class="w-full sm:w-72"
              :placeholder="t('data_issues.reconciliation.filter.asset_placeholder')"
              data-testid="reconciliation-asset-filter"
            />
            <RuiTextField
              v-model="modelAccountFilter"
              dense
              clearable
              details="hidden"
              prepend-icon="lu-search"
              class="w-full sm:w-60"
              :placeholder="t('data_issues.reconciliation.filter.account_placeholder')"
              data-testid="reconciliation-account-filter"
            />
            <RuiButton
              v-if="hasActiveFilters"
              size="sm"
              variant="text"
              color="primary"
              data-testid="reconciliation-clear-filters"
              @click="clearFilters()"
            >
              {{ t('data_issues.reconciliation.filter.clear') }}
            </RuiButton>
          </div>

          <FailureStrip
            v-if="filterFailure !== undefined"
            :title="t('data_issues.reconciliation.failure.filter')"
            :failure="filterFailure"
            data-testid="reconciliation-filter-error"
            @retry="retryFilter()"
          />

          <NoDataScreen
            v-if="isNeverCompared && !hasActiveFilters && totalBuckets(totals) === 0"
            icon="lu-scale"
            data-testid="reconciliation-never-checked"
          >
            <template #title>
              {{ t('data_issues.reconciliation.headline.never') }}
            </template>
            {{ neverCheckedDescription }}
          </NoDataScreen>

          <template v-else-if="accounts.length > 0">
            <ReconciliationTable
              :accounts="visible"
              :auto-expand="hasActiveFilters || isNeverCompared"
              :details="details"
              :view="view"
              :loading="summaryLoading || filterLoading"
              @expand="expandAccount($event)"
              @retry="retryAccount($event)"
              @load-more="loadMore($event)"
              @open-issue="openIssue($event)"
              @mark-spam="markSpam($event)"
              @inspect-trace="inspectTrace($event)"
            />

            <div
              v-if="hasActiveFilters && visible.length === 0 && !filterLoading && filterFailure === undefined"
              class="flex flex-wrap items-center gap-3 text-sm text-rui-text-secondary"
              data-testid="reconciliation-empty-filtered"
            >
              <span>{{ t('data_issues.reconciliation.filter.no_matches') }}</span>
              <RuiButton
                size="sm"
                variant="text"
                color="primary"
                @click="clearFilters()"
              >
                {{ t('data_issues.reconciliation.filter.clear') }}
              </RuiButton>
            </div>

            <div
              v-else-if="!hasActiveFilters && view === 'attention' && visible.length === 0"
              class="flex flex-wrap items-center gap-3 text-sm"
              data-testid="reconciliation-nothing-attention"
            >
              <RuiIcon
                name="lu-circle-check"
                size="16"
                class="text-rui-success"
              />
              <span>{{ t('data_issues.reconciliation.empty.nothing_attention') }}</span>
              <RuiButton
                size="sm"
                variant="text"
                color="primary"
                data-testid="reconciliation-show-all-empty"
                @click="selectView('all')"
              >
                {{ t('data_issues.reconciliation.view.show_all') }}
              </RuiButton>
            </div>

            <div
              v-else-if="view === 'attention' && hiddenBalanceCount > 0 && !hasActiveFilters"
              class="flex flex-wrap items-center gap-2 text-sm text-rui-text-secondary border-t border-default pt-3"
              data-testid="reconciliation-hidden-footer"
            >
              <RuiIcon
                name="lu-eye-off"
                size="14"
              />
              <span>{{ hiddenSummary }}</span>
              <RuiButton
                size="sm"
                variant="text"
                color="primary"
                data-testid="reconciliation-show-all"
                @click="selectView('all')"
              >
                {{ t('data_issues.reconciliation.view.show_all') }}
              </RuiButton>
            </div>
          </template>
        </div>
      </template>
    </div>

    <BucketTraceDrawer
      v-model="modelTraceOpen"
      :target="inspectedBucket"
      :refreshing="refreshing"
      :refresh-failure="refreshFailure"
      @retry="retry()"
    />
  </TablePageLayout>
</template>
