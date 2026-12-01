import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import type { GroupEventData, StandaloneEventData } from '@/modules/history/management/forms/form-types';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, watch } from 'vue';
import { useDataIssueDetailActions } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { type RemediationRequest, useDataIssueRemediationActions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';

export interface UseDataIssueSurfaceActionsReturn {
  /** Why the last dismiss, retry, reopen, or remediation failed, on whichever issue. */
  combinedActionFailure: ComputedRef<NamedFailure | undefined>;
  /** Whether any detail or inline remediation action is running for the open detail surface. */
  detailBusy: ComputedRef<boolean>;
  /** Failure scoped to the currently selected issue, preferring inline remediation errors when present. */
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
  onModalSaved: () => Promise<void>;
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
  let clearRemediationFailure = (): void => undefined;

  const {
    actionFailure,
    clearActionFailure,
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
  } = useDataIssueDetailActions(
    reload,
    issues,
    { onActionStart: () => clearRemediationFailure() },
  );

  const {
    actionFailure: remediationFailure,
    busy: remediationBusy,
    clearFailure: resetRemediationFailure,
    failedIssueId: remediationFailedIssueId,
    hasModalOpen: remediationModalOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelSubModalOpen,
    onModalSaved,
    runRemediation,
  } = useDataIssueRemediationActions(reload, {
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
    onStart: clearActionFailure,
  });

  clearRemediationFailure = resetRemediationFailure;

  const selectedRemediationFailure = computed<NamedFailure | undefined>(() => {
    const selectedId = get(modelSelectedIssue)?.id;
    return selectedId !== undefined && get(remediationFailedIssueId) === selectedId
      ? get(remediationFailure)
      : undefined;
  });

  const combinedActionFailure = computed<NamedFailure | undefined>(() => get(remediationFailure) ?? get(actionFailure));
  const detailFailure = computed<NamedFailure | undefined>(() => get(selectedRemediationFailure) ?? get(selectedIssueFailure));
  const detailBusy = computed<boolean>(() => get(modelActionBusy) || get(remediationBusy));

  watch(
    [modelDrawerOpen, (): number | undefined => get(modelSelectedIssue)?.id],
    ([open, selectedId], [, previousId]) => {
      if (!open || selectedId !== previousId)
        clearRemediationFailure();
    },
  );

  return {
    combinedActionFailure,
    detailBusy,
    detailFailure,
    modelActionBusy,
    modelDrawerOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelResolveOpen,
    modelSelectedIssue,
    modelSubModalOpen,
    onDismiss,
    onModalSaved,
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
