<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import { RuiButton, RuiChip, RuiIcon } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import DataIssueRemediationModals from '@/modules/history/data-issues/components/DataIssueRemediationModals.vue';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useIssueFailureSlot } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { useDataIssueRemediationActions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';
import {
  READINESS_STATUS_PRESENTATION,
  type ReadinessPresentationKey,
  type ReadinessStatus,
  type ReadinessStatusPresentation,
} from '@/modules/reports/readiness-types';
import ReportReadinessChecklist from '@/modules/reports/ReportReadinessChecklist.vue';
import { useReportReadiness } from '@/modules/reports/use-report-readiness';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const { endTs, startTs } = defineProps<{
  startTs?: number;
  endTs?: number;
}>();

const { t } = useI18n({ useScope: 'global' });

const {
  clearUpdateCostBasisError,
  enabled,
  error,
  groupedIssues,
  invertedRange,
  isCostBasisRunning,
  issuesError,
  issuesLoading,
  loading,
  modelExpanded,
  readiness,
  refresh,
  updateCostBasis,
  updateCostBasisError,
} = useReportReadiness({
  endTs: () => endTs,
  startTs: () => startTs,
});
const { refreshSummary } = useDataIssuesSummary();

async function refreshAfterRemediation(): Promise<void> {
  await Promise.all([refresh(), refreshSummary()]);
}

const failureSlot = useIssueFailureSlot();

const {
  actionFailure,
  activeRequest,
  busy: actionBusy,
  modelEventForm,
  modelMatchingOpen,
  modelPriceUpdate,
  modelSubModalOpen,
  runRemediation,
  succeededRequest,
} = useDataIssueRemediationActions(refreshAfterRemediation, { failureSlot });

const accountingRulesRoute: RouteLocationRaw = { name: '/settings/accounting/' };

const visible = computed<boolean>(() => enabled && (get(invertedRange) || Boolean(get(error)) || get(loading) || get(readiness) !== undefined));

const status = computed<ReadinessStatus>(() => {
  const current = get(readiness);
  if (!current)
    return get(loading) ? 'loading' : 'stale';
  if (current.stale)
    return 'stale';
  if (current.openIssuesCount > 0 || !current.ready)
    return 'blocked';
  return 'ready';
});

const openIssuesCount = computed<number>(() => get(readiness)?.openIssuesCount ?? 0);
const numUnruledEvents = computed<number>(() => get(readiness)?.numUnruledEvents ?? 0);

const presentation = computed<ReadinessStatusPresentation>(() => {
  const currentStatus = get(status);
  const key: ReadinessPresentationKey = currentStatus === 'stale' && get(isCostBasisRunning) ? 'stale-running' : currentStatus;
  return READINESS_STATUS_PRESENTATION[key];
});

const badgeText = computed<string>(() => {
  const { badgeKey } = get(presentation);
  if (get(status) === 'blocked')
    return t(badgeKey, { count: get(openIssuesCount) }, get(openIssuesCount));
  return t(badgeKey);
});

const periodEndSeconds = computed<number | undefined>(() => {
  const evaluatedThroughTs = get(readiness)?.evaluatedThroughTs;
  if (evaluatedThroughTs !== null && evaluatedThroughTs !== undefined && evaluatedThroughTs > 0)
    return Math.floor(evaluatedThroughTs / 1000);
  return endTs !== undefined && endTs > 0 ? endTs : undefined;
});

/** Keeps the period's end on the links to the issues page, as the checklist's own links do. */
const periodEndQuery = computed<Record<string, string>>(() => {
  const end = get(periodEndSeconds);
  const query: Record<string, string> = {};
  if (end !== undefined)
    query[DataIssuesFilterKeys.END] = end.toString();
  return query;
});

const allIssuesRoute = computed<RouteLocationRaw>(() => dataIssuesRoute(get(periodEndQuery)));
const confirmedIssuesRoute = computed<RouteLocationRaw>(() => dataIssuesRoute({ manualOnly: 'true', ...get(periodEndQuery) }));

const inlineFailure = computed<{ failure: unknown; title: string } | undefined>(() => {
  const remediationError = get(actionFailure);
  if (remediationError)
    return remediationError;
  const costBasisError = get(updateCostBasisError);
  if (costBasisError)
    return { failure: costBasisError, title: t('profit_loss_report.readiness.update_cost_basis_error') };
  return undefined;
});

function clearFailures(): void {
  failureSlot.clear();
  clearUpdateCostBasisError();
}

function handleRefresh(): void {
  clearFailures();
  startPromise(refresh());
}

function handleUpdateCostBasis(): void {
  clearFailures();
  startPromise(updateCostBasis());
}

function toggleChecklist(): void {
  set(modelExpanded, !get(modelExpanded));
}

function setCollapseStyle(el: Element, maxHeight: string, opacity: string, reflow = false): void {
  if (!(el instanceof HTMLElement))
    return;
  if (reflow)
    el.getBoundingClientRect();
  el.style.maxHeight = maxHeight;
  el.style.opacity = opacity;
}

function onChecklistEnter(el: Element): void {
  if (el instanceof HTMLElement)
    setCollapseStyle(el, `${el.scrollHeight}px`, '1', true);
}

function onChecklistBeforeLeave(el: Element): void {
  if (el instanceof HTMLElement)
    setCollapseStyle(el, `${el.scrollHeight}px`, '1');
}

watch([() => startTs, () => endTs], () => {
  clearFailures();
});

watch(openIssuesCount, (count) => {
  if (count === 0)
    failureSlot.clear();
});
</script>

<template>
  <section
    v-if="visible"
    class="rounded-rui-card border p-4 transition-colors"
    :class="invertedRange ? 'border-rui-divider' : presentation.borderClass"
    data-testid="report-readiness-banner"
    :data-status="status"
  >
    <div
      v-if="invertedRange"
      class="flex items-center gap-2 text-sm text-rui-text-secondary"
      data-testid="report-readiness-inverted-range"
    >
      <RuiIcon
        name="lu-info"
        size="16"
      />
      {{ t('profit_loss_report.readiness.inverted_range') }}
    </div>

    <FailureStrip
      v-else-if="error"
      :title="t('profit_loss_report.readiness.load_error')"
      :failure="error"
      data-testid="report-readiness-error"
      @retry="handleRefresh()"
    />

    <div
      v-else
      class="flex flex-col gap-2"
    >
      <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div class="flex flex-1 flex-wrap items-center gap-x-2.5 gap-y-1.5 min-w-[260px]">
          <RuiChip
            :color="presentation.color"
            variant="tonal"
            size="sm"
            data-testid="report-readiness-badge"
          >
            <div class="flex items-center gap-1.5">
              <RuiIcon
                :name="presentation.icon"
                size="14"
                :class="presentation.spin ? 'animate-spin' : undefined"
              />
              <span :class="status === 'blocked' ? 'tabular-nums' : undefined">{{ badgeText }}</span>
            </div>
          </RuiChip>

          <RuiChip
            v-if="status === 'stale' && openIssuesCount > 0"
            color="warning"
            variant="outlined"
            size="sm"
            data-testid="report-readiness-stale-open-issues"
          >
            <div class="flex items-center gap-1.5">
              <RuiIcon
                name="lu-shield-alert"
                size="14"
              />
              <span class="tabular-nums">
                {{ t('profit_loss_report.readiness.blocked_badge', { count: openIssuesCount }, openIssuesCount) }}
              </span>
            </div>
          </RuiChip>

          <span class="text-sm text-rui-text-secondary">
            {{ t(presentation.hintKey) }}
          </span>

          <RouterLink
            v-if="numUnruledEvents > 0"
            :to="accountingRulesRoute"
            class="inline-flex"
            data-testid="report-readiness-unruled-pill"
          >
            <RuiChip
              color="info"
              variant="outlined"
              size="sm"
              class="cursor-pointer hover:bg-rui-info/10"
            >
              <div class="flex items-center gap-1.5">
                <RuiIcon
                  name="lu-info"
                  size="14"
                />
                <span class="tabular-nums">
                  {{ t('profit_loss_report.readiness.unruled_events', { count: numUnruledEvents }, numUnruledEvents) }}
                </span>
              </div>
            </RuiChip>
          </RouterLink>
        </div>

        <div class="flex flex-wrap items-center gap-1.5 shrink-0">
          <RouterLink
            #default="{ href, navigate }"
            :to="confirmedIssuesRoute"
            custom
          >
            <RuiButton
              tag="a"
              :href="href"
              variant="text"
              size="sm"
              data-testid="report-readiness-confirmed-link"
              @click="navigate($event)"
            >
              {{ t('profit_loss_report.readiness.view_confirmed') }}
            </RuiButton>
          </RouterLink>
          <RouterLink
            #default="{ href, navigate }"
            :to="allIssuesRoute"
            custom
          >
            <RuiButton
              tag="a"
              :href="href"
              variant="text"
              size="sm"
              data-testid="report-readiness-inbox-link"
              @click="navigate($event)"
            >
              {{ t('data_issues.panel.view_all') }}
            </RuiButton>
          </RouterLink>
          <RuiButton
            v-if="status === 'stale'"
            variant="outlined"
            color="primary"
            size="sm"
            :loading="isCostBasisRunning"
            :disabled="isCostBasisRunning"
            data-testid="report-readiness-update-cost-basis"
            @click="handleUpdateCostBasis()"
          >
            {{ t('profit_loss_report.readiness.update_cost_basis') }}
          </RuiButton>
          <RuiButton
            v-if="openIssuesCount > 0"
            variant="outlined"
            color="primary"
            size="sm"
            :aria-expanded="modelExpanded"
            data-testid="report-readiness-toggle"
            @click="toggleChecklist()"
          >
            {{ modelExpanded ? t('profit_loss_report.readiness.hide_checklist') : t('profit_loss_report.readiness.review_issues') }}
            <template #append>
              <RuiIcon
                :name="modelExpanded ? 'lu-chevron-up' : 'lu-chevron-down'"
                size="16"
              />
            </template>
          </RuiButton>
          <RuiButton
            variant="text"
            icon
            size="sm"
            :loading="loading"
            :aria-label="t('common.refresh')"
            data-testid="report-readiness-refresh"
            @click="handleRefresh()"
          >
            <RuiIcon
              name="lu-refresh-ccw"
              size="16"
            />
          </RuiButton>
        </div>
      </div>

      <FailureStrip
        v-if="inlineFailure"
        :title="inlineFailure.title"
        :failure="inlineFailure.failure"
        data-testid="report-readiness-action-failure"
      />

      <Transition
        enter-active-class="overflow-hidden transition-[max-height,opacity] duration-200 ease-out"
        leave-active-class="overflow-hidden transition-[max-height,opacity] duration-200 ease-in"
        @before-enter="setCollapseStyle($event, '0px', '0')"
        @enter="onChecklistEnter($event)"
        @after-enter="setCollapseStyle($event, '', '')"
        @before-leave="onChecklistBeforeLeave($event)"
        @leave="setCollapseStyle($event, '0px', '0', true)"
        @after-leave="setCollapseStyle($event, '', '')"
      >
        <ReportReadinessChecklist
          v-if="modelExpanded && openIssuesCount > 0"
          :active-request="activeRequest"
          :succeeded-request="succeededRequest"
          :groups="groupedIssues"
          :loading="loading || issuesLoading"
          :busy="actionBusy"
          :error="issuesError"
          :to-timestamp="periodEndSeconds"
          @action="runRemediation($event)"
          @retry="handleRefresh()"
        />
      </Transition>
    </div>

    <DataIssueRemediationModals
      v-model:price-update="modelPriceUpdate"
      v-model:event-form="modelEventForm"
      v-model:matching-open="modelMatchingOpen"
      v-model:sub-modal-open="modelSubModalOpen"
      @saved="startPromise(refreshAfterRemediation())"
    />
  </section>
</template>
