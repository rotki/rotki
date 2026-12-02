<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import type { IssueGroup } from '@/modules/reports/use-report-readiness';
import { RuiChip, RuiProgress } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import DataIssueKindChip from '@/modules/history/data-issues/components/DataIssueKindChip.vue';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import ReportReadinessIssueRow from '@/modules/reports/ReportReadinessIssueRow.vue';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const { activeRequest, busy = false, error, groups, loading = false, succeededRequest, toTimestamp } = defineProps<{
  activeRequest?: RemediationRequest;
  /** The inline remediation that last succeeded, said in its issue's row. */
  succeededRequest?: RemediationRequest;
  groups: IssueGroup[];
  loading?: boolean;
  busy?: boolean;
  error?: unknown;
  /** Optional upper period bound in unix seconds to preserve on group "View all" links. */
  toTimestamp?: number;
}>();

const emit = defineEmits<{
  action: [request: RemediationRequest];
  retry: [];
}>();

const { t } = useI18n({ useScope: 'global' });

function kindIssuesRoute(kind: IssueGroup['kind']): RouteLocationRaw {
  return dataIssuesRoute({
    kind,
    ...(toTimestamp !== undefined && toTimestamp > 0 ? { [DataIssuesFilterKeys.END]: toTimestamp.toString() } : {}),
  });
}
</script>

<template>
  <div
    class="mt-3 border-t border-rui-divider pt-3 flex flex-col gap-3"
    data-testid="report-readiness-checklist"
  >
    <FailureStrip
      v-if="error"
      :title="t('profit_loss_report.readiness.checklist_error')"
      :failure="error"
      data-testid="report-readiness-checklist-error"
      @retry="emit('retry')"
    />

    <div
      v-else-if="loading && groups.length === 0"
      class="flex items-center justify-center py-4"
      data-testid="report-readiness-checklist-loading"
    >
      <RuiProgress
        variant="indeterminate"
        circular
        size="24"
        thickness="2"
        color="primary"
      />
    </div>

    <div
      v-for="group in groups"
      :key="group.kind"
      class="rounded-rui-card border border-rui-divider bg-rui-surface overflow-hidden"
      data-testid="report-readiness-group"
      :data-kind="group.kind"
    >
      <div class="flex items-center justify-between gap-2 px-3 py-2 bg-rui-grey-50 dark:bg-rui-grey-900 border-b border-rui-divider">
        <DataIssueKindChip :kind="group.kind" />
        <RuiChip
          size="sm"
          variant="tonal"
          class="tabular-nums"
          data-testid="report-readiness-group-count"
        >
          {{ group.totalCount }}
        </RuiChip>
      </div>
      <ul
        v-if="group.issues.length > 0"
        class="divide-y divide-rui-divider list-none pl-0 m-0"
      >
        <ReportReadinessIssueRow
          v-for="issue in group.issues"
          :key="issue.id"
          :issue="issue"
          :busy="busy"
          :active-action="activeRequest?.issue.id === issue.id ? activeRequest.action : undefined"
          :succeeded-action="succeededRequest?.issue.id === issue.id ? succeededRequest.action : undefined"
          @action="emit('action', $event)"
        />
      </ul>
      <div
        v-if="group.issues.length < group.totalCount"
        class="flex items-center justify-between gap-2 px-3 py-2 text-xs text-rui-text-secondary bg-rui-grey-50/60 dark:bg-rui-grey-900/60"
        :class="group.issues.length > 0 ? 'border-t border-rui-divider' : ''"
        data-testid="report-readiness-group-truncated"
      >
        <span class="tabular-nums">
          {{ t('profit_loss_report.readiness.showing_of_total', { shown: group.issues.length, total: group.totalCount }) }}
        </span>
        <RouterLink
          :to="kindIssuesRoute(group.kind)"
          class="font-medium text-rui-primary hover:underline"
          data-testid="report-readiness-group-view-all"
        >
          {{ t('data_issues.panel.view_all') }}
        </RouterLink>
      </div>
    </div>
  </div>
</template>
