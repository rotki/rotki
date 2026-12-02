import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import type { GroupEventData, StandaloneEventData } from '@/modules/history/management/forms/form-types';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, toValue, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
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
  /** Which inline remediation action last succeeded on the open selected issue. */
  succeededRemediationAction: ComputedRef<InlineRemediationAction | undefined>;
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
  const { t } = useI18n({ useScope: 'global' });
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

  function closeDetail(): void {
    set(modelDrawerOpen, false);
    set(modelSelectedIssue, undefined);
  }

  /**
   * Re-reads the selected issue and shows it, closing the drawer once it is resolved, dismissed or gone.
   *
   * @remarks
   * A read that fails for another reason is named in the drawer, so it never keeps showing an
   * issue it could not confirm without saying so. A cancellation says nothing about the issue.
   */
  async function refreshSelectedIssue(issueId: number): Promise<void> {
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    const result = await getIssue(issueId);
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    if (!result.ok) {
      if (result.error.type === 'not-found')
        closeDetail();
      else if (!isRequestCancellation(result.error.cause))
        failureSlot.report(issueId, t('data_issues.detail.refresh_error'), result.error);
      return;
    }
    set(modelSelectedIssue, result.value);
    if (!NON_TERMINAL_STATES.includes(result.value.state))
      set(modelDrawerOpen, false);
  }

  const {
    activeRequest,
    busy: remediationBusy,
    clearSucceeded,
    hasModalOpen: remediationModalOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelSubModalOpen,
    runRemediation,
    succeededRequest,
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

  const succeededRemediationAction = computed<InlineRemediationAction | undefined>(() => {
    const succeeded = get(succeededRequest);
    const selectedId = get(modelSelectedIssue)?.id;
    return succeeded && selectedId !== undefined && succeeded.issue.id === selectedId
      ? succeeded.action
      : undefined;
  });

  const detailBusy = computed<boolean>(() => get(modelActionBusy) || get(remediationBusy));

  /**
   * Reads the open issue on its own when a reloaded list no longer carries it.
   *
   * @remarks
   * Some actions (ignoring or unignoring an asset, ignoring a group) only resolve an issue when the
   * next cost basis run finishes, long after the action itself, and the resolved issue drops out of
   * the default filter. A row still in the list updates the drawer through the detail actions. An
   * action in flight refreshes the drawer itself, and a terminal issue the user opened on purpose
   * is left alone.
   */
  watch((): DataIssue[] => toValue(issues), (updatedIssues) => {
    const selected = get(modelSelectedIssue);
    if (!selected || !get(modelDrawerOpen) || get(detailBusy) || !NON_TERMINAL_STATES.includes(selected.state))
      return;
    if (!updatedIssues.some(issue => issue.id === selected.id))
      startPromise(refreshSelectedIssue(selected.id));
  });

  watch(
    [modelDrawerOpen, (): number | undefined => get(modelSelectedIssue)?.id],
    ([open, selectedId], [wasOpen, previousId]) => {
      if ((wasOpen && !open) || (previousId !== undefined && selectedId !== previousId)) {
        failureSlot.clear();
        clearSucceeded();
      }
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
    succeededRemediationAction,
  };
}
