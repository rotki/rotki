import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import type { GroupEventData, StandaloneEventData } from '@/modules/history/management/forms/form-types';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, watch } from 'vue';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssueDetailActions } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { type InlineRemediationAction, type RemediationRequest, useDataIssueRemediationActions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';

export interface UseDataIssueSurfaceActionsReturn {
  /** Which inline remediation action is currently running for the open selected issue. */
  activeRemediationAction: ComputedRef<InlineRemediationAction | undefined>;
  /** Why the last dismiss, retry, reopen, or remediation failed, on whichever issue. */
  combinedActionFailure: Readonly<Ref<NamedFailure | undefined>>;
  /** Whether any detail or inline remediation action is running for the open detail surface. */
  detailBusy: ComputedRef<boolean>;
  /** Failure scoped to the currently selected issue. */
  detailFailure: ComputedRef<NamedFailure | undefined>;
  modelActionBusy: Ref<boolean>;
  modelDrawerOpen: Ref<boolean>;
  modelEventForm: Ref<GroupEventData | StandaloneEventData | undefined>;
  modelMatchingOpen: Ref<boolean>;
  modelPriceUpdate: Ref<EventPriceUpdatePayload | undefined>;
  modelResolveOpen: Ref<boolean>;
  modelSelectedIssue: Ref<DataIssue | undefined>;
  modelSubModalOpen: Ref<boolean>;
  onDismiss: (id: number) => Promise<void>;
  onReopen: (id: number) => Promise<void>;
  onResolveConfirm: (note: string | undefined) => Promise<void>;
  onResolveRequest: () => void;
  onRetry: (id: number) => Promise<void>;
  openDetail: (issue: DataIssue) => void;
  remediationModalOpen: ComputedRef<boolean>;
  resolveFailure: Readonly<Ref<DataIssueError | undefined>>;
  runRemediation: (request: RemediationRequest) => Promise<void>;
}

/**
 * Coordinates the detail-drawer actions and inline remediation actions for a data-issues surface
 * (full page or pinned panel), keeping selected-issue state, failure scoping, and navigation in sync.
 */
export function useDataIssueSurfaceActions(
  reload: () => Promise<void>,
  issues: MaybeRefOrGetter<DataIssue[]>,
  navigate: (target: RouteLocationRaw) => Promise<void>,
): UseDataIssueSurfaceActionsReturn {
  const { getIssue } = useDataIssuesApi();

  const {
    actionFailure,
    failureSlot,
    modelActionBusy,
    modelDrawerOpen,
    modelResolveOpen,
    modelSelectedIssue,
    onDismiss,
    onReopen,
    onResolveConfirm,
    onResolveRequest,
    onRetry,
    openDetail,
    resolveFailure,
    selectedIssueFailure,
  } = useDataIssueDetailActions(reload, issues);

  async function refreshSelectedIssue(issueId: number): Promise<void> {
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    const result = await getIssue(issueId);
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    if (!result.ok) {
      if (result.error.type === 'not-found') {
        set(modelDrawerOpen, false);
        set(modelSelectedIssue, undefined);
      }
      return;
    }
    set(modelSelectedIssue, result.value);
    if (result.value.state === IssueState.RESOLVED || result.value.state === IssueState.DISMISSED)
      set(modelDrawerOpen, false);
  }

  const {
    activeRequest,
    busy: remediationBusy,
    hasModalOpen: remediationModalOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelSubModalOpen,
    runRemediation,
  } = useDataIssueRemediationActions(reload, {
    failureSlot,
    onIssueChanged: refreshSelectedIssue,
    onIssueResolved: (updated) => {
      set(modelSelectedIssue, updated);
      set(modelDrawerOpen, false);
    },
    onIssueUpdated: (updated) => {
      set(modelSelectedIssue, updated);
    },
    onNavigate: async (target) => {
      set(modelDrawerOpen, false);
      await navigate(target);
    },
  });

  const activeRemediationAction = computed<InlineRemediationAction | undefined>(() => {
    const current = get(activeRequest);
    const selectedId = get(modelSelectedIssue)?.id;
    return current && selectedId !== undefined && current.issue.id === selectedId
      ? current.action
      : undefined;
  });

  const detailBusy = computed<boolean>(() => get(modelActionBusy) || get(remediationBusy));

  watch(
    [modelDrawerOpen, (): number | undefined => get(modelSelectedIssue)?.id],
    ([open, selectedId], [wasOpen, previousId]) => {
      if ((wasOpen && !open) || (previousId !== undefined && selectedId !== previousId))
        failureSlot.clear();
    },
  );

  return {
    activeRemediationAction,
    combinedActionFailure: actionFailure,
    detailBusy,
    detailFailure: selectedIssueFailure,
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
    onResolveRequest,
    onRetry,
    openDetail,
    remediationModalOpen,
    resolveFailure,
    runRemediation,
  };
}
