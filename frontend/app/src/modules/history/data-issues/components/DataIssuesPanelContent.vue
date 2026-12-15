<script setup lang="ts">
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import type { RemediationTimelineItem } from '@/modules/history/data-issues/types';
import { RuiAlert, RuiButton, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, onMounted, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { watchDebounced } from '@/modules/core/common/async/scoped-timers';
import { usePillBarLabels } from '@/modules/core/table/pill/composables/use-pill-bar-labels';
import PillFilterBar from '@/modules/core/table/pill/PillFilterBar.vue';
import DataIssueDecodingReview from '@/modules/history/data-issues/components/DataIssueDecodingReview.vue';
import DataIssueDetailContent from '@/modules/history/data-issues/components/DataIssueDetailContent.vue';
import DataIssuePanelCard from '@/modules/history/data-issues/components/DataIssuePanelCard.vue';
import DataIssueRemediationModals from '@/modules/history/data-issues/components/DataIssueRemediationModals.vue';
import DataIssuesProcessingState from '@/modules/history/data-issues/components/DataIssuesProcessingState.vue';
import ResolveManuallyDialog from '@/modules/history/data-issues/components/ResolveManuallyDialog.vue';
import { ITEM_HEIGHT, useDataIssuesPanel } from '@/modules/history/data-issues/use-data-issues-panel';
import { usePanelFilterEngagement } from '@/modules/history/data-issues/use-panel-filter-engagement';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import PinnedDetailSheet from '@/modules/shell/pinned/PinnedDetailSheet.vue';

/** Mirrors whether a stacked detail/resolve overlay is open, so the host drawer can stay stateless. */
const subDialogOpen = defineModel<boolean>('subDialogOpen', { default: false });

const emit = defineEmits<{
  close: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const review = ref<RemediationTimelineItem>();
const panelFilters = ref<Filters>({});

const pillLabels = usePillBarLabels();
const hasPanelFilters = computed<boolean>(() => Object.keys(get(panelFilters)).length > 0);

const filterWrapper = useTemplateRef<HTMLElement>('filterWrapper');
const filterEngaged = usePanelFilterEngagement(filterWrapper);

const {
  activeRemediationAction,
  allIssuesRoute,
  succeededRemediationAction,
  clearSelection,
  combinedActionFailure,
  containerProps,
  detailBusy,
  detailFailure,
  error,
  goToEvent,
  hasActiveSelection,
  healthError,
  healthFailed,
  isActiveRow,
  isEmpty,
  isHealthCurrent,
  isWaitingForProcessing,
  loadedOnce,
  loading,
  loadingMore,
  modelActionBusy,
  modelDrawerOpen,
  modelEventForm,
  modelMatchingOpen,
  modelPriceUpdate,
  modelResolveOpen,
  modelSelectedIssue,
  modelSubModalOpen,
  onDismiss,
  onReopen,
  onResolveConfirm,
  onResolveFromCard,
  onResolveRequest,
  onRetry,
  openDetail,
  panelFields,
  processingStatus,
  processNow,
  refreshList,
  reloadAll,
  remediationModalOpen,
  resolveFailure,
  runRemediation,
  selectedSpamAssessment,
  visibleRows,
  wrapperProps,
} = useDataIssuesPanel(panelFilters);

const isAllClear = computed<boolean>(() =>
  get(loadedOnce) && get(isEmpty) && !get(hasPanelFilters) && !get(error) && get(isHealthCurrent),
);

watch([modelDrawerOpen, modelResolveOpen, filterEngaged, review, remediationModalOpen], ([drawer, resolve, filter, comparison, modal]) => {
  set(subDialogOpen, drawer || resolve || filter || !!comparison || modal);
});

watchDebounced(panelFilters, () => {
  startPromise(refreshList());
}, { debounce: 300, deep: true });

onMounted(() => {
  startPromise(reloadAll());
});
</script>

<template>
  <div class="h-full flex-1 min-h-0 overflow-hidden flex flex-col relative">
    <div
      ref="filterWrapper"
      class="px-3 py-2 border-b border-default shrink-0"
    >
      <PillFilterBar
        v-model:matches="panelFilters"
        :fields="panelFields"
        :labels="pillLabels"
      />
    </div>

    <div
      v-if="hasActiveSelection"
      class="flex items-center justify-between gap-2 px-3 py-1.5 border-b border-default bg-rui-primary/5 text-caption"
      data-testid="data-issues-panel-active-selection"
    >
      <span class="text-rui-text-secondary truncate">
        {{ t('data_issues.panel.highlighting_event') }}
      </span>
      <RuiButton
        variant="text"
        color="primary"
        size="sm"
        class="shrink-0"
        data-testid="data-issues-panel-clear-selection"
        @click="clearSelection()"
      >
        {{ t('data_issues.panel.clear_selection') }}
      </RuiButton>
    </div>

    <RuiAlert
      v-if="error && !isEmpty"
      type="error"
      class="mx-3 mt-2 shrink-0"
      :title="t('data_table.fetch_failed')"
      data-testid="data-issues-panel-refresh-error"
    >
      <div class="flex flex-col items-start gap-2">
        <span class="break-words">{{ error.message }}</span>
        <RuiButton
          size="sm"
          color="error"
          variant="outlined"
          @click="startPromise(refreshList())"
        >
          {{ t('common.actions.retry') }}
        </RuiButton>
      </div>
    </RuiAlert>

    <FailureStrip
      v-if="combinedActionFailure && !modelDrawerOpen"
      class="mx-3 mt-2 shrink-0"
      :title="combinedActionFailure.title"
      :failure="combinedActionFailure.failure"
      data-testid="data-issues-panel-action-failure"
    />

    <DataIssuesProcessingState
      v-if="!isEmpty && isWaitingForProcessing"
      variant="banner"
      class="mx-3 mt-2 shrink-0"
      :status="processingStatus"
      @process="processNow()"
    />

    <div
      v-if="loading && isEmpty"
      class="flex flex-1 items-center justify-center"
    >
      <RuiProgress
        variant="indeterminate"
        circular
        size="32"
        thickness="2"
        color="primary"
      />
    </div>

    <div
      v-else-if="isEmpty && error"
      class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-2"
      data-testid="data-issues-panel-error"
    >
      <RuiIcon
        size="40px"
        color="error"
        name="lu-circle-alert"
      />
      <div class="text-rui-text text-body-1">
        {{ t('data_table.fetch_failed') }}
      </div>
      <div class="text-rui-text-secondary text-body-2 break-words">
        {{ error.message }}
      </div>
      <RuiButton
        variant="text"
        color="primary"
        @click="startPromise(refreshList())"
      >
        {{ t('common.actions.retry') }}
      </RuiButton>
    </div>

    <div
      v-else-if="isEmpty && hasPanelFilters"
      class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-2 text-rui-text-secondary"
    >
      <RuiIcon
        size="40px"
        name="lu-funnel-x"
      />
      <div class="text-body-2">
        {{ t('data_issues.empty.filtered') }}
      </div>
    </div>

    <DataIssuesProcessingState
      v-else-if="isEmpty && isWaitingForProcessing"
      variant="panel"
      :status="processingStatus"
      @process="processNow()"
    />

    <div
      v-else-if="isEmpty && healthFailed"
      class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-2"
      data-testid="data-issues-panel-health-error"
    >
      <RuiIcon
        size="40px"
        color="error"
        name="lu-circle-alert"
      />
      <div class="text-rui-text text-body-1">
        {{ t('data_issues.health.error') }}
      </div>
      <div
        v-if="healthError"
        class="text-rui-text-secondary text-body-2 break-words"
      >
        {{ healthError.message }}
      </div>
      <RuiButton
        variant="text"
        color="primary"
        @click="startPromise(reloadAll())"
      >
        {{ t('common.actions.retry') }}
      </RuiButton>
    </div>

    <div
      v-else-if="isEmpty && !loadedOnce"
      class="flex flex-1 items-center justify-center"
    >
      <RuiProgress
        variant="indeterminate"
        circular
        size="32"
        thickness="2"
        color="primary"
      />
    </div>

    <div
      v-else-if="isAllClear"
      class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-2"
      data-testid="data-issues-panel-all-clear"
    >
      <RuiIcon
        size="64px"
        color="success"
        name="lu-shield-check"
      />
      <div class="text-rui-text text-lg mt-2">
        {{ t('data_issues.empty.all_clear_title') }}
      </div>
      <div class="text-rui-text-secondary text-body-2">
        {{ t('data_issues.empty.all_clear_subtitle') }}
      </div>
    </div>

    <div
      v-else-if="isEmpty"
      class="flex flex-col items-center justify-center flex-1 px-6 text-center gap-2 text-rui-text-secondary"
    >
      <RuiIcon
        size="40px"
        name="lu-clock"
      />
      <div class="text-body-2">
        {{ t('data_issues.empty.waiting_processing_title') }}
      </div>
    </div>

    <div
      v-else
      v-bind="containerProps"
      class="grow px-3 py-2"
      data-testid="data-issues-panel-list"
    >
      <div v-bind="wrapperProps">
        <div
          v-for="{ data: row, index } in visibleRows"
          :key="index"
          :style="{ height: `${ITEM_HEIGHT}px` }"
          class="pb-2"
        >
          <DataIssuePanelCard
            :issue="row.issue"
            :description="row.description"
            :event-route="row.eventRoute"
            :spam-assessment="row.spamAssessment"
            :active="isActiveRow(row)"
            @open="openDetail(row.issue)"
            @goto="goToEvent($event)"
            @dismiss="onDismiss($event.id)"
            @reopen="onReopen($event.id)"
            @retry="onRetry($event.id)"
            @resolve="onResolveFromCard($event)"
          />
        </div>
      </div>
      <div
        v-if="loadingMore"
        class="sticky bottom-0 flex justify-center py-1"
      >
        <RuiProgress
          variant="indeterminate"
          circular
          size="20"
          thickness="2"
          color="primary"
        />
      </div>
    </div>

    <div class="p-3 flex justify-end border-t border-default">
      <RouterLink
        :to="allIssuesRoute"
        custom
      >
        <template #default="{ href, navigate }">
          <RuiButton
            tag="a"
            :href="href"
            variant="text"
            color="primary"
            data-testid="data-issues-panel-view-all"
            @click="emit('close'); navigate($event)"
          >
            <template #append>
              <RuiIcon
                name="lu-arrow-right"
                size="18"
              />
            </template>
            {{ t('data_issues.panel.view_all') }}
          </RuiButton>
        </template>
      </RouterLink>
    </div>

    <PinnedDetailSheet
      v-model="modelDrawerOpen"
      :label="t('data_issues.detail.title')"
      :suspended="remediationModalOpen || modelResolveOpen"
    >
      <DataIssueDetailContent
        :issue="modelSelectedIssue"
        :active-action="activeRemediationAction"
        :succeeded-action="succeededRemediationAction"
        :spam-assessment="selectedSpamAssessment"
        :busy="detailBusy"
        :failure="detailFailure"
        @close="modelDrawerOpen = false"
        @dismiss="onDismiss($event)"
        @remediate="runRemediation($event)"
        @reopen="onReopen($event)"
        @retry="onRetry($event)"
        @resolve="onResolveRequest()"
        @review="review = $event; modelDrawerOpen = false"
      />
    </PinnedDetailSheet>

    <DataIssueDecodingReview
      v-model="review"
      :asset="modelSelectedIssue?.asset"
      @navigate="emit('close')"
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
      @saved="reloadAll()"
    />
  </div>
</template>
